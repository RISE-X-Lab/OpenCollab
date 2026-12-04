from __future__ import annotations

import asyncio
import copy
import inspect
import logging
import os
import threading
import time
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager, contextmanager
from dataclasses import dataclass, replace
from enum import Enum
from typing import TYPE_CHECKING, Any, Awaitable, Callable

from opencollab.application._session_run_shared import _FILTERED_OUTPUT_REASON, _TRUNCATED_OUTPUT_REASON
from opencollab.application.async_timeout import await_owned_operation, consume_task_result
from opencollab.application.autosave import AutoSaveSubscriber, SaveOperation
from opencollab.application.compaction_summary import _with_transcript_recovery_note
from opencollab.application.event_bus import EventBus
from opencollab.application.exception_notes import add_exception_note
from opencollab.application.ports import (
    _AUTOSAVE_EXPORT_SOURCE_SEQUENCE,
    AutosaveOwnershipStorePort,
    EnvironmentPort,
    JournalSnapshotStorePort,
    LLMPort,
    PermissionPort,
    SafetyPolicyPort,
    SessionStorePort,
    SnapshotCapacityError,
    SnapshotReplacementStorePort,
    SnapshotSequenceConflict,
    SnapshotStorePort,
    TracePort,
    _autosave_journal_contention,
    _checkpoint_publication,
    _CheckpointPublication,
)
from opencollab.application.session_run import SessionRunUseCase
from opencollab.application.session_snapshot import (
    _restore_active_turn_start,
    _restore_anthropic_history,
    _restore_history_summary,
    _restore_pending_row,
    _restore_phase,
    _restore_queued_external_user_turn,
    _serialize_anthropic_history,
    _serialize_history_summary,
    _serialize_pending_row,
    _snapshot_int,
    _snapshot_nonnegative_float,
    _snapshot_nonnegative_int,
)
from opencollab.application.shaping import AutoCompactShaper, ShaperPipeline
from opencollab.application.tool_execution import ToolExecutionUseCase
from opencollab.domain.agent import Agent
from opencollab.domain.events import SessionRuntimeEvent as SessionEvent
from opencollab.domain.pending import PendingRow, RowKind, RowStatus
from opencollab.domain.session import SessionPhase, SessionState, is_pending_user_message, same_snapshot_value
from opencollab.domain.tool_loops import LoopState

if TYPE_CHECKING:
    from opencollab.application.scheduler import LaunchSpec

logger = logging.getLogger(__name__)

_TOOL_STEP_SAVE_FAILED = "completed tool step could not be persisted"
_TOOL_STEP_SAVE_MISSING = "completed tool step was not saved"

class SessionBusyError(RuntimeError):
    """Raised when a public operation would interleave an active session turn."""

class _InheritedLimit(Enum):
    RUNTIME = "runtime"

@dataclass
class _SharedLLMOwnership:
    owners: int = 1

@dataclass
class SessionRuntime:
    """Pre-built collaborators a ``Session`` facade keeps as attributes.

    Not frozen: ``Session`` reassigns a few attributes during lifecycle
    operations (e.g. setting permission policy propagates through the
    tool processor); keeping this mutable keeps the facade simple.
    """

    state: SessionState
    event_bus: EventBus
    llm: LLMPort
    store: SessionStorePort
    tool_execution: ToolExecutionUseCase
    runner: SessionRunUseCase
    auto_save_path: str | None
    auto_save_subscriber: AutoSaveSubscriber | None = None
    owns_llm: bool = False
    run_id: str | None = None
    context_summarizer: Any | None = None

class Session:
    """Public facade for a stateful agent session.

    This application-layer facade owns session lifecycle state access but not
    concrete collaborator construction. Callers must pass a pre-built
    ``SessionRuntime`` from the composition root.
    A missing tracer inherits the runtime's recorder. Assigning ``None`` to
    ``session.tracer`` after construction disables recording.
    Omitted limits inherit the runtime. Explicit ``None`` removes a limit.
    """

    def __init__(
        self,
        agent: Agent,
        *,
        runtime: SessionRuntime,
        env: EnvironmentPort | None = None,
        tracer: TracePort | None = None,
        max_budget_tokens: int | None | _InheritedLimit = _InheritedLimit.RUNTIME,
        max_steps: int | None | _InheritedLimit = _InheritedLimit.RUNTIME,
        auto_save_path: str | None = None,
        permission_policy: PermissionPort | None = None,
        safety_policy: SafetyPolicyPort | None = None,
        default_cancel_event: asyncio.Event | None = None,
    ):
        self.agent = runtime.runner.agent
        self.env = env
        self.tracer = tracer if tracer is not None else runtime.runner.tracer
        self._permission_policy = permission_policy
        self._safety_policy = safety_policy
        # Preserve the caller's spelling while binding storage to the session's directory.
        self._configured_auto_save_path = auto_save_path
        self._auto_save_path = _bind_snapshot_path(runtime.store, auto_save_path) if auto_save_path else auto_save_path
        self.run_id = runtime.run_id
        self._launch_state = "not_applied"
        self._applied_launch: object | None = None
        # The public facade owns turn admission. The runner protects its own
        # cleanup, but callers can otherwise interleave a new message or a
        # second run with the same mutable FSM.
        self._turn_lock = asyncio.Lock()
        self._checkpointing_turn = False
        self._owned_runtime_closers: list[Callable[[], Awaitable[None]]] = []

        self.state = runtime.state
        self.event_bus = runtime.event_bus
        self._llm = runtime.llm
        self.store = runtime.store
        self.tool_execution = runtime.tool_execution
        self.tool_execution.loop_reservation_checkpoint = self._checkpoint_loop_reservation
        self.tool_execution.tool_results_checkpoint = self._track_tool_results
        self.runner = runtime.runner
        # Inherited workflow stops remain active alongside per-turn capture events.
        self.runner.default_cancel_event = default_cancel_event
        self.max_budget_tokens = (
            self.runner.max_budget_tokens
            if max_budget_tokens is _InheritedLimit.RUNTIME else max_budget_tokens
        )
        self.max_steps = (
            self.runner.max_steps if max_steps is _InheritedLimit.RUNTIME else max_steps
        )
        self._context_summarizer = runtime.context_summarizer
        # Set again now that the runner and the tool executor exist, so both
        # write through this session's identity rather than the one the
        # runtime was built with.
        self.tracer = self._tracer
        self._auto_save_subscriber = runtime.auto_save_subscriber
        self.runner.provider_usage_checkpoint = self.enqueue_auto_save
        self.runner.provider_retry_usage_checkpoint = self._checkpoint_provider_retry_usage
        if self._auto_save_subscriber is not None:
            self.runner.tool_step_checkpoint = self._checkpoint_tool_step
        self._owns_llm = runtime.owns_llm
        self._shared_llm_ownership: _SharedLLMOwnership | None = None
        self._llm_closed = False
        self._llm_close_lock = asyncio.Lock()
        self._llm_close_error: BaseException | None = None
        self._terminal_checkpoint_error: Exception | None = None
        self._auto_save_sequence = 0
        self._auto_save_reserved_sequence = 0
        self._auto_save_visible_sequence = 0
        self._auto_save_export_source_sequence: int | None = None
        self._auto_save_conflict: str | None = None
        self._auto_save_message_count = 0
        self._auto_save_messages: list[dict] | None = None
        self._auto_save_rewrite_from: int | None = 0
        self._auto_save_rewrite_revision = 0
        self._auto_save_lock = threading.Lock()
        self._autosave_writer: Callable[[], None] | None = None
        self._autosave_writer_references = 0
        self._autosave_acquisition: asyncio.Task[None] | None = None
        self._background_autosave_acquisition: asyncio.Task[None] | None = None
        self._background_autosave_contended: asyncio.Future[bool] | None = None
        self._run_cleanup_loop: asyncio.AbstractEventLoop | None = None
        self._auto_save_checkpoint_lock = threading.RLock()
        self._auto_save_pending_checkpoints: set[int] = set()
        self._auto_save_seen_result_hashes: set[str] = set()
        self._next_auto_save_checkpoint = 1
        self._loop_checkpoint_results: list[dict] = []
        self._loop_checkpoint_prefix: list[dict] = []
        self._loop_checkpoint_step = -1
        # Keep facade readers on the runtime's Environment instance.
        if env is None:
            self.env = self.tool_execution.environment

    @property
    def env(self) -> EnvironmentPort | None:
        return self._env

    @env.setter
    def env(self, value: EnvironmentPort | None) -> None:
        self._env = value
        if hasattr(self, "tool_execution"):
            self.tool_execution.environment = value

    @property
    def tracer(self) -> TracePort | None:
        return self._tracer

    @tracer.setter
    def tracer(self, value: TracePort | None) -> None:
        # Bind any tracer that supports it to this session, read live: a
        # snapshot restores ``state.aid`` after the tracer is set, and a
        # caller may hand in a plain tracer at any point.
        for_identity = getattr(value, "for_identity", None)
        if callable(for_identity):
            value = for_identity(self._trace_identity)
        self._tracer = value
        if hasattr(self, "tool_execution"):
            self.tool_execution.tracer = value
        if hasattr(self, "runner"):
            self.runner.tracer = value

    def _trace_identity(self) -> tuple[int | None, Any]:
        state = getattr(self, "state", None)
        return (
            getattr(state, "aid", None) if state is not None else None,
            getattr(self.agent, "name", None),
        )

    @property
    def max_budget_tokens(self) -> int | None:
        return self.runner.max_budget_tokens if hasattr(self, "runner") else self._max_budget_tokens

    @max_budget_tokens.setter
    def max_budget_tokens(self, value: int | None) -> None:
        self._max_budget_tokens = value
        if hasattr(self, "runner"):
            self.runner.max_budget_tokens = value

    @property
    def max_steps(self) -> int | None:
        return self._max_steps

    @max_steps.setter
    def max_steps(self, value: int | None) -> None:
        self._max_steps = value
        if hasattr(self, "runner"):
            self.runner.max_steps = value

    @property
    def permission_policy(self) -> PermissionPort | None:
        return self._permission_policy

    @permission_policy.setter
    def permission_policy(self, value: PermissionPort | None) -> None:
        self._permission_policy = value
        if hasattr(self, "tool_execution"):
            self.tool_execution.permission_policy = value

    @property
    def auto_save_path(self) -> str | None:
        return self._configured_auto_save_path

    @property
    def pending_execution_tasks(self) -> tuple[asyncio.Task[Any], ...]:
        """Model and tool operations still settling after the turn returned."""
        owned = {
            *self.runner.pending_cleanup_tasks,
            *getattr(self.tool_execution, "pending_cleanup_tasks", ()),
        }
        return tuple(task for task in owned if not task.done())

    @property
    def pending_cleanup_tasks(self) -> tuple[asyncio.Task[Any], ...]:
        """Execution and subscriber work that must finish before teardown."""
        owned = {*self.pending_execution_tasks, *self.event_bus.pending_tasks}
        if self._autosave_acquisition is not None:
            owned.add(self._autosave_acquisition)
        return tuple(task for task in owned if not task.done())

    @property
    def persistence_errors(self) -> tuple[Exception, ...]:
        """Sticky subscriber persistence failures visible to run boundaries."""
        errors: list[Exception] = []
        seen: set[int] = set()
        for subscriber in self.event_bus.subscribers:
            error = getattr(subscriber, "last_error", None)
            if isinstance(error, Exception) and id(error) not in seen:
                errors.append(error)
                seen.add(id(error))
        error = self._terminal_checkpoint_error
        if isinstance(error, Exception) and id(error) not in seen:
            errors.append(error)
        return tuple(errors)

    async def aclose(self) -> None:
        """Release the owned model transport after its last session snapshot closes."""
        await self._close_owned_runtimes()
        async with self._llm_close_lock:
            if self._llm_close_error is not None:
                raise self._llm_close_error
            if not self._owns_llm or self._llm_closed:
                self._finish_run_control()
                return
            self._llm_closed = True
            if self._shared_llm_ownership is not None:
                self._shared_llm_ownership.owners -= 1
                if self._shared_llm_ownership.owners:
                    self._finish_run_control()
                    return
            close = getattr(self._llm, "close", None)
            if not callable(close):
                close = getattr(self._llm, "aclose", None)
            if callable(close):
                try:
                    outcome = close()
                    if inspect.isawaitable(outcome):
                        await outcome
                except BaseException as exc:
                    self._llm_close_error = exc
                    self.runner._emit_run_event("error", error_type=type(exc).__name__, message=str(exc))
                    raise
            self._finish_run_control()

    def _finish_run_control(self) -> None:
        with self._auto_save_lock:
            if self._autosave_writer is not None:
                # Cleanup observers can reopen the autosave as soon as they are notified.
                self._run_cleanup_loop = asyncio.get_running_loop()
                return
        self.runner.finish_run_control(lambda: self.pending_cleanup_tasks)

    def _share_llm_ownership(self, snapshot: Session) -> None:
        if self._owns_llm:
            if self._shared_llm_ownership is None:
                self._shared_llm_ownership = _SharedLLMOwnership()
            self._shared_llm_ownership.owners += 1
            snapshot._shared_llm_ownership = self._shared_llm_ownership
            snapshot._owns_llm = True

    def own_runtime(
        self, close: Callable[[], Awaitable[None]], *, reserve_tokens: Callable[[], int] | None = None,
    ) -> None:
        """Stop attached work before terminal persistence and transport closure."""
        self._owned_runtime_closers.append(close)
        if reserve_tokens is not None:
            self.runner.budget_reservations.append(reserve_tokens)

    async def _close_owned_runtimes(self) -> None:
        for close in self._owned_runtime_closers:
            await await_owned_operation(close(), propagate_cancellation=False)

    @property
    def messages(self) -> list[dict]:
        return self.state.messages

    @messages.setter
    def messages(self, value: list[dict]) -> None:
        self.state.replace_messages(value)
        if hasattr(self, "_auto_save_rewrite_from"):
            self._mark_auto_save_rewrite(0)

    @property
    def used_tokens(self) -> int:
        return self.state.used_tokens

    @used_tokens.setter
    def used_tokens(self, value: int) -> None:
        self.state.set_used_tokens(value)

    @property
    def step_count(self) -> int:
        return self.state.step_count

    @step_count.setter
    def step_count(self, value: int) -> None:
        self.state.set_step_count(value)

    @property
    def markup_recovered(self) -> int:
        return self.state.markup_recovered

    @property
    def is_done(self) -> bool:
        return self.state.is_done

    @is_done.setter
    def is_done(self, value: bool) -> None:
        if value:
            self.state.mark_done()
        else:
            self.state.clear_done()

    @property
    def _recent_call_hashes(self) -> list[str]:
        return self.state.turn.recent_call_hashes

    @_recent_call_hashes.setter
    def _recent_call_hashes(self, value: list[str]) -> None:
        self.state.replace_recent_tool_hashes(value)

    @property
    def phase(self) -> SessionPhase:
        return self.state.phase

    @phase.setter
    def phase(self, value: SessionPhase) -> None:
        self.state.set_phase(value)

    @contextmanager
    def _autosave_access(
        self, path: str | None, *, settle: bool = False, require_current: bool = False,
    ) -> Iterator[None]:
        store = self.store
        if not path or not isinstance(store, AutosaveOwnershipStorePort):
            yield
            return

        if _same_snapshot_path(path, self._auto_save_path):
            with self._auto_save_lock:
                if self._autosave_writer is None:
                    expected = (
                        max(self._auto_save_sequence, self._auto_save_visible_sequence)
                        if require_current else None
                    )
                    self._autosave_writer = _acquire_autosave_writer(store, path, expected)
                self._autosave_writer_references += 1
            release = self._release_autosave_writer
        else:
            release = _acquire_autosave_writer(store, path)

        try:
            yield
        finally:
            if settle:
                self._release_after_autosave_settles(release)
            else:
                release()

    def _release_autosave_writer(self) -> None:
        with self._auto_save_lock:
            self._autosave_writer_references -= 1
            if self._autosave_writer_references:
                return
            assert self._autosave_writer is not None
            self._autosave_writer()
            self._autosave_writer = None
            cleanup_loop = self._run_cleanup_loop
            self._run_cleanup_loop = None
        if cleanup_loop is not None and not cleanup_loop.is_closed():
            cleanup_loop.call_soon_threadsafe(self._finish_run_control)

    def _release_after_autosave_settles(self, release: Callable[[], None]) -> None:
        pending = self.pending_cleanup_tasks
        if pending:
            # Recheck after existing completion callbacks can queue the late usage write.
            pending[0].add_done_callback(lambda _: self._release_after_autosave_settles(release))
        else:
            release()

    @asynccontextmanager
    async def _turn_autosave_access(self) -> AsyncIterator[None]:
        path = self._auto_save_path
        if not path or not isinstance(self.store, AutosaveOwnershipStorePort):
            yield
            return

        access = self._autosave_access(path, settle=True, require_current=True)

        async def acquire() -> None:
            # The journal lock can be held by another reader or writer.
            await await_owned_operation(asyncio.to_thread(access.__enter__))

        owner = asyncio.create_task(acquire())
        self._autosave_acquisition = owner
        try:
            await await_owned_operation(owner, propagate_cancellation=True)
            yield
        finally:
            self._autosave_acquisition = None
            if not owner.cancelled() and owner.exception() is None:
                access.__exit__(None, None, None)

    async def run_loop(self, cancel_event: asyncio.Event | None = None) -> str:
        if self._turn_lock.locked() or self.runner.pending_cleanup_tasks:
            raise SessionBusyError("session already has an active turn")
        async with self._turn_lock:
            async with self._turn_autosave_access():
                return await self._run_turn(cancel_event)

    async def _run_turn(self, cancel_event: asyncio.Event | None) -> str:
        primary_error: BaseException | None = None
        self.runner._completed_turn_output = None
        try:
            output = await self.runner.run_loop(cancel_event)
            truncated_answer = (
                self.state.phase is SessionPhase.STOPPED
                and self.state.terminal_reason == _TRUNCATED_OUTPUT_REASON
                and self.state.completed_turn_start_message_index is not None
            )
            if (
                self.runner._completed_turn_output is None and output
                and (self.state.phase is SessionPhase.DONE or truncated_answer)
            ):
                self.runner._completed_turn_output = (time.monotonic(), output)
            return output
        except asyncio.CancelledError as exc:
            # Direct task cancellation must terminalize the FSM before propagating,
            # otherwise the facade rejects the next user turn as permanently busy.
            primary_error = exc
            if not self.state.phase.is_terminal():
                self.state.cancel()
            self._append_restore_results_for_open_tool_calls(
                content=(
                    "Tool execution interrupted by session cancellation. "
                    "The execution outcome is unknown."
                ),
                exclude_ids=set(self.state.pending_events.rows),
                completed_results=self._completed_tool_results(),
            )
            raise
        except BaseException as exc:
            primary_error = exc
            # Cancellation closes this exchange itself. Any other failure leaves
            # the assistant tool call in history, so the next request is invalid
            # unless those ids are answered before the exception propagates.
            try:
                self._close_failed_tool_exchange()
            except Exception as close_error:
                add_exception_note(
                    exc,
                    "open tool calls could not be closed: "
                    f"{type(close_error).__name__}: {close_error}",
                )
            raise
        finally:
            runtimes_closed = False
            if self.state.phase.is_terminal() or primary_error is not None:
                try:
                    await self._close_owned_runtimes()
                except BaseException as cleanup_error:
                    if primary_error is None:
                        raise
                    add_exception_note(primary_error, f"owned runtime cleanup also failed: {cleanup_error}")
                else:
                    runtimes_closed = True
            self.runner._record_run_terminal()
            self._checkpointing_turn = runtimes_closed
            try:
                await self._checkpoint_terminal_snapshot(defer_journal_reset=primary_error is None)
            except Exception as checkpoint_error:
                if primary_error is None:
                    raise
                add_exception_note(
                    primary_error,
                    "terminal checkpoint also failed: "
                    f"{type(checkpoint_error).__name__}: {checkpoint_error}",
                )
            finally:
                self._checkpointing_turn = False

    async def _checkpoint_terminal_snapshot(self, *, defer_journal_reset: bool = False) -> None:
        if not self.state.phase.is_terminal() and self.state.phase is not SessionPhase.AWAITING_EVENTS:
            return
        subscriber = self._auto_save_subscriber
        failures = subscriber.failure_count if subscriber is not None else 0
        owner = self.enqueue_auto_save()
        if owner is not None:
            await await_owned_operation(
                owner,
                propagate_cancellation=True,
            )
        if self.state.phase is SessionPhase.AWAITING_EVENTS:
            # The pending rows and their elapsed time are now complete. Persist
            # this suspension without emitting the step_end reserved for resume.
            return
        with self._auto_save_lock:
            if self._auto_save_conflict is not None:
                # The autosave worker already reported the ownership conflict.
                return
        # Journal-backed autosave normally appends a delta. A terminal turn
        # must also publish a self-contained base snapshot: callers and crash
        # recovery may read the base file directly, without replaying its
        # sidecar journal.
        path = self._auto_save_path
        if not path or not isinstance(self.store, JournalSnapshotStorePort):
            return

        if subscriber is not None and subscriber.failure_count != failures:
            defer_journal_reset = False

        async def checkpoint() -> None:
            token = _checkpoint_publication.set(_CheckpointPublication(path, defer_journal_reset))
            try:
                await asyncio.to_thread(self.save, path)
            except Exception as exc:
                self._terminal_checkpoint_error = exc
                raise
            finally:
                _checkpoint_publication.reset(token)

        await await_owned_operation(
            checkpoint(),
            propagate_cancellation=True,
        )

    async def add_user_message(self, content: str) -> None:
        if (
            self._turn_lock.locked()
            or self.runner.pending_cleanup_tasks
            or self.state.pending_external_user_turn is not None
            or (self.state.phase is not SessionPhase.IDLE and not self.state.phase.is_terminal())
        ):
            raise SessionBusyError("session already has an active turn")
        async with self._turn_lock:
            async with self._turn_autosave_access():
                deferred = not self.state.pending_events.is_empty()
                submitted = self.state.submitted_summary
                if not deferred and submitted is not None:
                    self._append_submission_answer(self.state, submitted)
                self.state.append_queued_external_user_turn(content, defer=deferred)
                if deferred and submitted is not None:
                    # The admission autosave may be reopened before the child reply arrives.
                    self.state.resume_to_idle()
                    self.state.set_phase(SessionPhase.AWAITING_EVENTS)
                else:
                    self.state.reset_for_user_turn()
                    self.runner.reset_runtime_for_user_turn()
                await self.event_bus.emit(SessionEvent(type="user_message_appended"))

    def apply_launch(self, launch: "LaunchSpec") -> None:
        """Apply launch-time persistence as a one-shot lifecycle step.

        Resumes from ``launch.session_file`` if it exists, otherwise seeds the
        auto-save file. Idempotent: a second call is a no-op, so live message
        state is never clobbered by a re-resume and the seed file is not
        re-truncated. The ongoing per-event ``AutoSaveSubscriber`` (wired at
        construction) is a separate concern and unaffected.
        """
        if self._launch_state == "applied":
            if launch != self._applied_launch:
                raise ValueError(
                    "session already applied a different launch specification"
                )
            return
        if self._launch_state == "applying":
            raise SessionBusyError("session launch persistence is already applying")

        self._launch_state = "applying"
        try:
            resumable = bool(
                launch.session_file
                and (
                    os.path.exists(launch.session_file)
                    or (
                        isinstance(self.store, JournalSnapshotStorePort)
                        and self.store.has_snapshot(launch.session_file)
                    )
                )
            )
            if launch.session_file and resumable:
                self.restore(launch.session_file)
            elif launch.auto_save_path:
                self.save(launch.auto_save_path)
        except BaseException:
            self._launch_state = "not_applied"
            raise
        else:
            self._applied_launch = launch
            self._launch_state = "applied"

    def restore(self, path: str, *, aid: int | None = None) -> None:
        """Restore a snapshot or legacy transcript, with an optional agent ID override."""
        if self._turn_lock.locked() or self.pending_cleanup_tasks:
            raise SessionBusyError("session cannot be restored while runtime work is active")
        with self._autosave_access(self._auto_save_path):
            snapshot = _read_session_snapshot(self.store, path, self.agent.system_prompt)
            self._restore_snapshot(path, snapshot, aid=aid)

    def _restore_snapshot(self, path: str, snapshot: dict[str, Any], *, aid: int | None) -> None:
        messages = list(snapshot.get("messages", []))
        raw_state = snapshot.get("session_state")
        restored = SessionState(
            messages=[],
            aid=aid if aid is not None else _snapshot_int(snapshot.get("aid"), default=self.state.aid),
        )
        restored.replace_messages(messages, restoring=True)
        pending_messages = snapshot.get("pending_messages", [])
        restored.pending_user_messages = (
            [
                dict(message)
                for message in pending_messages
                if isinstance(message, dict)
            ]
            if isinstance(pending_messages, list)
            else []
        )
        if not isinstance(raw_state, dict):
            # A message-only (or pre-runtime-state) snapshot has no authority
            # over the current session's counters, phase, or pending work. Build
            # a complete clean state first, then update the existing object so
            # the runner and tool executor retain their shared state reference.
            self._append_restore_results_for_open_tool_calls(restored)
            self._publish_restored_state(restored, snapshot, path)
            return

        restored.pending_external_user_turn = _restore_queued_external_user_turn(
            raw_state.get("pending_external_user_turn"), restored.messages
        )
        restored.anthropic_history = _restore_anthropic_history(raw_state.get("anthropic_history"), restored.messages)
        restored.history_summary = _restore_history_summary(raw_state.get("history_summary"), restored.messages)
        restored_turn_start = _restore_active_turn_start(
            raw_state.get("active_turn_start_message_index"), restored.messages
        )

        restored.set_used_tokens(_snapshot_nonnegative_int(raw_state.get("used_tokens")))
        restored.set_context_tokens(
            _snapshot_nonnegative_int(raw_state.get("context_tokens"))
        )
        restored.set_step_count(_snapshot_nonnegative_int(raw_state.get("step_count")))
        restored.markup_recovered = _snapshot_nonnegative_int(
            raw_state.get("markup_recovered")
        )
        hashes = raw_state.get("recent_call_hashes")
        restored.replace_recent_tool_hashes(
            [str(value) for value in hashes] if isinstance(hashes, list) else []
        )
        restored.turn.reads_since_last_edit = _snapshot_nonnegative_int(
            raw_state.get("reads_since_last_edit")
        )
        restored.turn.has_landed_write = bool(
            raw_state.get("has_landed_write", False)
        )
        restored.turn.low_yield_since_progress = _snapshot_nonnegative_int(
            raw_state.get("low_yield_since_progress")
        )
        restored.turn.distinct_evidence_count = _snapshot_nonnegative_int(
            raw_state.get("distinct_evidence_count")
        )
        seen_hashes = raw_state.get("seen_result_hashes")
        restored.turn.seen_result_hashes = (
            {str(value) for value in seen_hashes}
            if isinstance(seen_hashes, list)
            else set()
        )
        ledger = raw_state.get("scout_ledger")
        restored.turn.scout_ledger = (
            [dict(card) for card in ledger if isinstance(card, dict)]
            if isinstance(ledger, list)
            else []
        )
        restored.turn.steps_since_progress = _snapshot_nonnegative_int(
            raw_state.get("steps_since_progress")
        )
        restored.wind_down_done = bool(raw_state.get("wind_down_done", False))
        if "wind_down_attempts" in raw_state:
            restored.wind_down_attempts = _snapshot_nonnegative_int(
                raw_state.get("wind_down_attempts")
            )
        else:
            # A legacy snapshot cannot prove whether its one retry was already
            # allocated. Preserve the budget contract by not granting another.
            restored.wind_down_attempts = 2 if restored.wind_down_done else 0
        restored.wind_down_token_mark = _snapshot_nonnegative_int(
            raw_state.get("wind_down_token_mark")
        )
        restored.budget_reserve_consumed = bool(
            raw_state.get("budget_reserve_consumed", restored.wind_down_done)
        )
        restored.turn.loop_blocked_since_progress = _snapshot_nonnegative_int(
            raw_state.get("loop_blocked_since_progress")
        )
        restored.turn.loop_state = LoopState.from_dict(
            raw_state.get("loop_state"),
            legacy_blocked_calls=restored.turn.loop_blocked_since_progress,
            active_keys=restored.turn.recent_call_hashes,
        )
        restored.turn.write_effect_unknown = raw_state.get("write_effect_unknown") is True
        restored.turn.last_progress_unknown = raw_state.get("last_progress_unknown") is True
        rows = raw_state.get("pending_events", [])
        if isinstance(rows, list):
            for value in rows:
                row = _restore_pending_row(value)
                if row is not None:
                    restored.pending_events.add(row)

        self._normalize_interrupted_snapshot_state(restored, raw_state, restored_turn_start)
        self._publish_restored_state(restored, snapshot, path)

    def _normalize_interrupted_snapshot_state(
        self,
        restored: SessionState,
        raw_state: dict[str, Any],
        restored_turn_start: int | None,
    ) -> None:
        phase = _restore_phase(raw_state.get("phase", SessionPhase.IDLE.value))
        saved_message_count = len(restored.messages)
        if phase is SessionPhase.ERROR and raw_state.get("terminal_reason") in (
            f"RuntimeError: {_TOOL_STEP_SAVE_FAILED}", f"RuntimeError: {_TOOL_STEP_SAVE_MISSING}",
        ):
            # The terminal save preserved the tool receipt after the step save failed.
            phase = SessionPhase.AUTOSAVING
        if phase is SessionPhase.AWAITING_EVENTS:
            self._complete_missing_pending_rows(restored)
            if restored_turn_start is None and not restored.pending_events.is_empty():
                # Legacy and malformed snapshots may not carry a valid answer
                # cursor. Future messages begin at the restored transcript end,
                # which excludes prior answers while retaining the resumed one.
                restored_turn_start = len(restored.messages)
        # In-flight provider/tool phases depend on process-local coroutines that
        # cannot survive a restored or forked session. AWAITING_EVENTS can
        # resume because pending child rows become explicit FAILED results.
        recoverable = {SessionPhase.AWAITING_EVENTS, *[p for p in SessionPhase if p.is_terminal()]}
        restored.set_phase(phase if phase in recoverable else SessionPhase.IDLE)
        if restored.phase is SessionPhase.AWAITING_EVENTS:
            restored.active_turn_start_message_index = restored_turn_start
        if phase is not SessionPhase.AWAITING_EVENTS:
            if not restored.pending_events.is_empty():
                self._append_restore_results_for_open_tool_calls(
                    restored, exclude_ids=set(restored.pending_events.rows),
                    completed_results=raw_state.get("loop_checkpoint_results"),
                )
            open_ids = set(self._open_tool_call_ids(restored))
            for message in restored.pending_events.ordered_results():
                if message["tool_call_id"] in open_ids:
                    restored.append_message(message)
            self._append_restore_results_for_open_tool_calls(
                restored, completed_results=raw_state.get("loop_checkpoint_results"),
            )
            # Rows from an interrupted non-awaiting phase have no live producer
            # after restoration. The explicit tool results above close the
            # provider protocol; keeping the stale sidecar rows would make the
            # scheduler's quiescence check wait forever after the resumed turn.
            restored.pending_events.clear()
        if (
            restored.phase is SessionPhase.AWAITING_EVENTS
            and restored.pending_events.is_empty()
        ):
            restored.set_phase(SessionPhase.IDLE)
            self._append_restore_results_for_open_tool_calls(restored)
        restored.pending_step_latency = (
            _snapshot_nonnegative_float(raw_state.get("pending_step_latency"))
            if restored.phase is SessionPhase.AWAITING_EVENTS
            else None
        )
        submitted_summary = raw_state.get("submitted_summary")
        restored.submitted_summary = (
            submitted_summary
            if restored.phase is SessionPhase.AWAITING_EVENTS and isinstance(submitted_summary, str)
            else None
        )
        restored.terminal_reason = (
            str(raw_state["terminal_reason"])
            if restored.phase.is_terminal()
            and raw_state.get("terminal_reason") is not None
            else None
        )
        if phase in {
            SessionPhase.EXECUTING_TOOLS, SessionPhase.AUTOSAVING, SessionPhase.STOPPED,
        } and isinstance(submitted_summary, str):
            # Cancellation may save a stopped turn before its accepted summary enters the transcript.
            self._append_submission_answer(restored, submitted_summary)
            if phase is not SessionPhase.STOPPED:
                restored.mark_done()
                restored.terminal_reason = "submitted"
        if restored.phase is SessionPhase.IDLE:
            counted_step = (
                raw_state.get("llm_step_started") is True
                and phase in {SessionPhase.IDLE, SessionPhase.PRECHECK, SessionPhase.CALLING_LLM}
                and restored.step_count > 0
            )
            # A saved step can precede its first response. Restored teammate
            # messages keep their existing recovery order in that case.
            started_user_call = (
                phase in {SessionPhase.AUTOSAVING, SessionPhase.CALLING_LLM, SessionPhase.IDLE}
                and restored.step_count > 0
                and saved_message_count > 0
                and restored_turn_start == saved_message_count
                and restored.messages[saved_message_count - 1].get("role") == "user"
            )
            has_pending_message = any(is_pending_user_message(message) for message in restored.pending_user_messages)
            # Wind-down records its token mark before the protected model call.
            wind_down_pending = (
                phase in {SessionPhase.IDLE, SessionPhase.PRECHECK, SessionPhase.AUTOSAVING, SessionPhase.CALLING_LLM}
                and restored.wind_down_done
                and restored.used_tokens == restored.wind_down_token_mark
            )
            restored.active_turn_start_message_index = (
                restored_turn_start
                if restored.pending_external_user_turn is None
                and restored_turn_start is not None
                and (
                    ((started_user_call or counted_step) and not has_pending_message)
                    or _snapshot_turn_needs_continuation(
                        restored.messages[restored_turn_start:saved_message_count],
                        wind_down_pending=wind_down_pending,
                    )
                )
                else None
            )
            restored.llm_step_started = counted_step and restored.active_turn_start_message_index is not None
        if restored.phase is SessionPhase.DONE or (
            restored.phase is SessionPhase.STOPPED and restored.terminal_reason == _FILTERED_OUTPUT_REASON
        ):
            completed_turn_start = _restore_active_turn_start(
                raw_state.get("completed_turn_start_message_index"), restored.messages,
            )
            restored.completed_turn_start_message_index = (
                completed_turn_start if completed_turn_start is not None else restored_turn_start
            )
        elif (
            (restored.phase is SessionPhase.STOPPED and restored.terminal_reason == _TRUNCATED_OUTPUT_REASON)
            or (restored.phase is SessionPhase.IDLE and restored.pending_external_user_turn is not None)
        ):
            restored.completed_turn_start_message_index = _restore_active_turn_start(
                raw_state.get("completed_turn_start_message_index"), restored.messages,
            )

    @staticmethod
    def _append_submission_answer(state: SessionState, summary: str) -> None:
        answer = {"role": "assistant", "content": summary}
        if not state.messages or state.messages[-1] != answer:
            state.append_message(answer)

    def _normalize_forked_state(self, state: SessionState, raw_state: dict[str, Any]) -> None:
        state.pending_events.clear()
        for value in raw_state.get("pending_events", []):
            row = _restore_pending_row(value)
            if row is not None:
                state.pending_events.add(row)
        turn_start = _restore_active_turn_start(
            raw_state.get("active_turn_start_message_index"), state.messages,
        )
        self._normalize_interrupted_snapshot_state(state, raw_state, turn_start)

    def _completed_tool_results(self) -> list[dict]:
        state = self.state
        return (
            [dict(row) for row in (*self._loop_checkpoint_prefix, *self._loop_checkpoint_results)]
            if state.step_count == self._loop_checkpoint_step
            and state.phase not in {SessionPhase.AUTOSAVING, SessionPhase.AWAITING_EVENTS}
            else []
        )

    def _fork_runtime_metadata(self) -> dict[str, Any]:
        state = self.state
        return {
            "phase": state.phase.value,
            "llm_step_started": state.llm_step_started,
            "pending_events": [_serialize_pending_row(row) for row in state.pending_events.rows.values()],
            "active_turn_start_message_index": state.active_turn_start_message_index,
            "completed_turn_start_message_index": state.completed_turn_start_message_index,
            "pending_step_latency": state.pending_step_latency,
            "submitted_summary": state.submitted_summary,
            "terminal_reason": state.terminal_reason,
            "loop_checkpoint_results": self._completed_tool_results(),
        }

    def _restore_auto_save_tracking(self, snapshot: dict[str, Any]) -> None:
        sequence = _snapshot_nonnegative_int(snapshot.get("_autosave_sequence"))
        self._auto_save_sequence = sequence
        self._auto_save_reserved_sequence = sequence
        self._auto_save_visible_sequence = 0
        export_source = snapshot.get(_AUTOSAVE_EXPORT_SOURCE_SEQUENCE)
        self._auto_save_export_source_sequence = (
            None if export_source is None else _snapshot_nonnegative_int(export_source)
        )
        self._auto_save_conflict = None
        stored_messages = snapshot.get("messages")
        self._auto_save_message_count = min(
            len(stored_messages) if isinstance(stored_messages, list) else 0,
            len(self.state.messages),
        )
        self._auto_save_messages = (
            copy.deepcopy(stored_messages)
            if isinstance(stored_messages, list) and self._auto_save_path
            and isinstance(self.store, JournalSnapshotStorePort) and self.state.anthropic_history is not None
            else None
        )
        self._auto_save_rewrite_from = None
        self._auto_save_seen_result_hashes = set(
            self.state.turn.seen_result_hashes
        )
        self._next_auto_save_checkpoint = (
            1 if sequence == 0 else 1 << sequence.bit_length()
        )

    def _checkpoint_restored_auto_save_target(
        self, source_path: str, restored: SessionState, snapshot: dict[str, Any],
    ) -> dict[str, Any]:
        target_path = self._auto_save_path
        if not target_path or _same_snapshot_path(source_path, target_path):
            return snapshot
        with self._auto_save_lock:
            messages, meta = self._snapshot_for_save(state=restored)
        source_sequence = _snapshot_nonnegative_int(
            snapshot.get(_AUTOSAVE_EXPORT_SOURCE_SEQUENCE, snapshot.get("_autosave_sequence")),
        )
        sequence = source_sequence
        if isinstance(self.store, JournalSnapshotStorePort):
            # Opening a writable copy advances its local cursor without advancing its source.
            meta[_AUTOSAVE_EXPORT_SOURCE_SEQUENCE] = source_sequence
            sequence += 1

            def checkpoint() -> None:
                token = _checkpoint_publication.set(_CheckpointPublication(target_path, defer_journal_reset=True))
                try:
                    self.store.checkpoint_snapshot(target_path, messages, meta=meta, sequence=sequence)
                finally:
                    _checkpoint_publication.reset(token)

            try:
                checkpoint()
            except SnapshotSequenceConflict:
                if not isinstance(self.store, SnapshotStorePort):
                    raise
                previous = self.store.load_snapshot(target_path, self.agent.system_prompt)
                previous_sequence = _snapshot_nonnegative_int(previous.get("_autosave_sequence"))
                previous_source_sequence = previous.get(_AUTOSAVE_EXPORT_SOURCE_SEQUENCE)
                saved_message_count = len(snapshot.get("messages", ()))
                recovered_rows = saved_message_count < len(messages)
                extends_transcript = _snapshot_extends_completed_transcript(previous, messages, meta)
                if extends_transcript:
                    sequence = previous_sequence + 1
                elif (
                    type(previous_source_sequence) is int
                    and previous_source_sequence == source_sequence
                    and previous_sequence >= sequence
                ):
                    # Publication at the same sequence requires an equivalent snapshot.
                    sequence = previous_sequence
                elif not recovered_rows or previous_sequence != sequence:
                    raise
                previous_messages = previous["messages"]
                if not extends_transcript and len(previous_messages) != len(messages):
                    raise
                timestamps = []
                if recovered_rows and not extends_transcript:
                    # A retry regenerates recovery rows with a new wall-clock time.
                    # The checkpoint still compares their content and every source row.
                    timestamps = [message.get("timestamp") for message in previous_messages[saved_message_count:]]
                    if not all(isinstance(timestamp, str) for timestamp in timestamps):
                        raise
                    for message, timestamp in zip(messages[saved_message_count:], timestamps):
                        message["timestamp"] = timestamp
                checkpoint()
                if timestamps:
                    restored.message_timestamps[saved_message_count:] = timestamps
        else:
            meta["_autosave_sequence"] = sequence
            self.store.save(target_path, messages, meta=meta)
        recovered = {**snapshot, "_autosave_sequence": sequence, "messages": messages}
        recovered.pop(_AUTOSAVE_EXPORT_SOURCE_SEQUENCE, None)
        if _AUTOSAVE_EXPORT_SOURCE_SEQUENCE in meta:
            recovered[_AUTOSAVE_EXPORT_SOURCE_SEQUENCE] = meta[_AUTOSAVE_EXPORT_SOURCE_SEQUENCE]
        return recovered

    def _publish_restored_state(
        self, restored: SessionState, snapshot: dict[str, Any], source_path: str,
    ) -> None:
        """Persist the candidate before replacing shared state and runtime cursors."""
        with self._auto_save_checkpoint_lock:
            snapshot = self._checkpoint_restored_auto_save_target(source_path, restored, snapshot)
            with self._auto_save_lock:
                self.runner.reset_for_restore()
                self.state.__dict__.clear()
                self.state.__dict__.update(restored.__dict__)
                self._loop_checkpoint_results = []
                self._loop_checkpoint_prefix = []
                self._loop_checkpoint_step = -1
                self._restore_auto_save_tracking(snapshot)
                self._restore_history_summary_cache(source_path)

    def _restore_history_summary_cache(self, source_path: str) -> None:
        summary = self.state.history_summary
        if summary is None:
            return
        segment, body = summary
        recovered = _with_transcript_recovery_note(body, self._auto_save_path or source_path)
        pending = [self.runner.shaper]
        while pending:
            shaper = pending.pop()
            if isinstance(shaper, ShaperPipeline):
                pending.extend(shaper._shapers)
            elif isinstance(shaper, AutoCompactShaper) and shaper.summarizer is self._context_summarizer:
                shaper._restore_summary(segment, recovered)

    def _open_tool_call_ids(
        self,
        state: SessionState | None = None,
    ) -> list[str]:
        # Pair calls and results in transcript order. Tool-call ids are expected
        # to be unique, but several OpenAI-compatible providers reuse short ids
        # such as ``call_1`` on later turns. A global "answered ids" set would
        # let an old result incorrectly close a newer interrupted call.
        open_ids: list[str] = []
        restored_state = state or self.state
        for message in restored_state.messages:
            if message.get("role") == "tool":
                tool_call_id = message.get("tool_call_id")
                if tool_call_id is None:
                    continue
                try:
                    open_ids.remove(str(tool_call_id))
                except ValueError:
                    pass
                continue
            if message.get("role") != "assistant":
                continue
            tool_calls = message.get("tool_calls")
            if not isinstance(tool_calls, list):
                continue
            for call in tool_calls:
                if not isinstance(call, dict) or not call.get("id"):
                    continue
                open_ids.append(str(call["id"]))
        return open_ids

    def _complete_missing_pending_rows(
        self,
        state: SessionState | None = None,
    ) -> None:
        restored_state = state or self.state
        existing = set(restored_state.pending_events.rows)
        for order, tool_call_id in enumerate(
            self._open_tool_call_ids(restored_state)
        ):
            if tool_call_id in existing:
                continue
            error = "deferred child state missing during session restore"
            restored_state.pending_events.add(
                PendingRow(
                    tool_call_id=tool_call_id,
                    kind=RowKind.CHILD_AGENT,
                    order=order,
                    status=RowStatus.FAILED,
                    result=error,
                    error=error,
                )
            )

    def _close_failed_tool_exchange(self) -> None:
        """Answer tool calls left open when a turn fails before it can finish them."""
        content = (
            "Tool execution interrupted because the session failed "
            "before its result was recorded."
        )
        completed = self._completed_tool_results()
        receipt_ids = {
            item["tool_call_id"]
            for item in completed
            if isinstance(item, dict) and isinstance(item.get("tool_call_id"), str)
        }
        pending_ids = set(self.state.pending_events.rows)
        interrupted = {
            tool_call_id
            for tool_call_id in self._open_tool_call_ids()
            if tool_call_id not in receipt_ids and tool_call_id not in pending_ids
        }
        self._release_interrupted_loop_owners(interrupted)
        self._append_restore_results_for_open_tool_calls(
            content=content,
            exclude_ids=pending_ids,
            completed_results=completed,
        )

    def _release_interrupted_loop_owners(self, tool_call_ids: set[str]) -> None:
        """Drop reservations for calls that failed before they ran.

        A saved retry checkpoint marks the call in flight. When that save fails,
        the tool never starts, and a later turn would reject every repeat as
        unresolved until the process reloads a snapshot.
        """
        if not tool_call_ids:
            return
        operations = self.state.turn.loop_state.operations
        for key, operation in list(operations.items()):
            if operation.inflight_tool_call_id in tool_call_ids:
                operations[key] = replace(operation, inflight_tool_call_id=None)

    def _append_restore_results_for_open_tool_calls(
        self,
        state: SessionState | None = None,
        *,
        content: str = "Tool execution interrupted by session restore.",
        exclude_ids: set[str] | None = None,
        completed_results: object = None,
    ) -> None:
        """Close assistant tool calls whose process-local execution was lost."""
        restored_state = state or self.state
        receipts = {
            item["tool_call_id"]: item["content"]
            for item in completed_results if isinstance(item, dict)
            and isinstance(item.get("tool_call_id"), str) and isinstance(item.get("content"), str)
        } if isinstance(completed_results, list) else {}
        for order, tool_call_id in enumerate(self._open_tool_call_ids(restored_state)):
            # Cancellation must retain rows whose delegated work still has a
            # producer. Restore has no surviving producer and closes all calls.
            if exclude_ids is not None and tool_call_id in exclude_ids:
                continue
            if exclude_ids is not None and not restored_state.pending_events.is_empty():
                completed = tool_call_id in receipts
                restored_state.pending_events.add(PendingRow(
                    tool_call_id=tool_call_id,
                    kind=RowKind.IMMEDIATE,
                    order=order,
                    status=RowStatus.DONE if completed else RowStatus.FAILED,
                    result=receipts.get(tool_call_id, content),
                    error=None if completed else content,
                ))
                continue
            restored_state.append_message(
                {
                    "role": "tool",
                    "tool_call_id": tool_call_id,
                    "content": receipts.get(tool_call_id, content),
                }
            )

    def save(self, path: str) -> None:
        path = _bind_snapshot_path(self.store, path)
        saving_autosave = _same_snapshot_path(path, self._auto_save_path)
        if not saving_autosave and self.state.phase.is_terminal() and self.runner.pending_cleanup_tasks:
            raise SessionBusyError("cannot export a terminal session while provider requests are still draining")
        with self._autosave_access(path, require_current=saving_autosave):
            self._save_snapshot(path, saving_autosave=saving_autosave)

    def _save_snapshot(self, path: str, *, saving_autosave: bool) -> None:
        if saving_autosave and isinstance(self.store, JournalSnapshotStorePort):
            # Freeze and publish after every operation already submitted by
            # this session. An older append may finish later, but replay will
            # skip its sequence and its completion cannot rewind our cursor.
            with self._auto_save_lock:
                messages, meta = self._snapshot_for_save()
                if self._auto_save_export_source_sequence is not None:
                    meta[_AUTOSAVE_EXPORT_SOURCE_SEQUENCE] = self._auto_save_export_source_sequence
                track_messages = self._auto_save_messages is not None or self.state.anthropic_history is not None
                tracked_messages = messages if track_messages else None
                sequence = self._reserve_auto_save_sequence()
                rewrite_revision = self._auto_save_rewrite_revision
                self._auto_save_pending_checkpoints.add(sequence)
            try:
                with self._auto_save_checkpoint_lock:
                    with self._auto_save_lock:
                        if sequence < self._auto_save_sequence:
                            return
                    active = _checkpoint_publication.get()
                    publication = _CheckpointPublication(
                        path, active is not None and active.path == path and active.defer_journal_reset,
                    )
                    token = _checkpoint_publication.set(publication)
                    try:
                        self.store.checkpoint_snapshot(path, messages, meta=meta, sequence=sequence)
                        publication.synced = True
                    finally:
                        _checkpoint_publication.reset(token)
                        with self._auto_save_lock:
                            if publication.synced:
                                self._auto_save_sequence = sequence
                                self._auto_save_visible_sequence = 0
                                self._auto_save_message_count = len(messages)
                                self._auto_save_messages = tracked_messages
                                self._auto_save_conflict = None
                                if self._auto_save_rewrite_revision == rewrite_revision:
                                    self._auto_save_rewrite_from = None
                                self._auto_save_seen_result_hashes = set(meta["session_state"]["seen_result_hashes"])
                                self._next_auto_save_checkpoint = 1 << sequence.bit_length()
                            elif publication.visible:
                                # The rename is ours. A later delta must still cover the unsynced base.
                                self._auto_save_visible_sequence = sequence
            finally:
                with self._auto_save_lock:
                    self._auto_save_pending_checkpoints.discard(sequence)
            return
        with self._auto_save_lock:
            messages, meta = self._snapshot_for_save()
            # Keep the source's fork point across writes to the local working copy.
            export_source = self._auto_save_export_source_sequence
            if export_source is None:
                export_source = self._auto_save_reserved_sequence
            meta["_autosave_sequence"] = export_source
            if self._auto_save_path is not None or self._auto_save_export_source_sequence is not None:
                meta[_AUTOSAVE_EXPORT_SOURCE_SEQUENCE] = export_source
        self.store.save(path, messages, meta=meta)

    def _snapshot_for_save(
        self, message_start: int = 0, *, state: SessionState | None = None,
    ) -> tuple[list[dict], dict]:
        """Freeze one internally consistent payload before persistence starts."""
        state = self.state if state is None else state
        meta = {
            "snapshot_version": 1,
            "aid": state.aid,
            "role": self.agent.name,
            "model": getattr(self.agent, "model", None),
            "session_state": {
                "used_tokens": state.used_tokens,
                "context_tokens": state.context_tokens,
                "step_count": state.step_count,
                "llm_step_started": state.llm_step_started,
                "markup_recovered": state.markup_recovered,
                "recent_call_hashes": list(state.turn.recent_call_hashes),
                "reads_since_last_edit": state.turn.reads_since_last_edit,
                "has_landed_write": state.turn.has_landed_write,
                "low_yield_since_progress": state.turn.low_yield_since_progress,
                "distinct_evidence_count": state.turn.distinct_evidence_count,
                "seen_result_hashes": sorted(state.turn.seen_result_hashes),
                "scout_ledger": [dict(card) for card in state.turn.scout_ledger],
                "steps_since_progress": state.turn.steps_since_progress,
                "wind_down_done": state.wind_down_done,
                "wind_down_attempts": state.wind_down_attempts,
                "wind_down_token_mark": state.wind_down_token_mark,
                "budget_reserve_consumed": state.budget_reserve_consumed,
                "loop_blocked_since_progress": state.turn.loop_blocked_since_progress,
                "loop_state": state.turn.loop_state.to_dict(),
                "write_effect_unknown": state.turn.write_effect_unknown,
                "last_progress_unknown": state.turn.last_progress_unknown,
                "phase": state.phase.value,
                "terminal_reason": state.terminal_reason,
                "pending_events": [_serialize_pending_row(row) for row in state.pending_events.rows.values()],
                "pending_external_user_turn": copy.deepcopy(
                    state.pending_external_user_turn
                ),
                "active_turn_start_message_index": state.active_turn_start_message_index,
                "completed_turn_start_message_index": state.completed_turn_start_message_index,
                "pending_step_latency": state.pending_step_latency,
                "submitted_summary": state.submitted_summary,
                "anthropic_history": _serialize_anthropic_history(state),
            },
        }
        if self.run_id is not None:
            meta["run_id"] = self.run_id
        if state.history_summary is not None:
            meta["session_state"]["history_summary"] = _serialize_history_summary(state)
        if state is self.state:
            if state.step_count != self._loop_checkpoint_step or state.phase in {
                SessionPhase.AUTOSAVING, SessionPhase.AWAITING_EVENTS, SessionPhase.DONE,
            }:
                self._loop_checkpoint_results = []
                self._loop_checkpoint_prefix = []
            if self._loop_checkpoint_results or self._loop_checkpoint_prefix:
                meta["session_state"]["loop_checkpoint_results"] = [
                    dict(row) for row in (*self._loop_checkpoint_prefix, *self._loop_checkpoint_results)
                ]
        if state.pending_user_messages:
            meta["pending_messages"] = state.enriched_pending_user_messages()
        return (
            copy.deepcopy(state.enriched_messages(message_start)),
            copy.deepcopy(meta),
        )

    def _prepare_auto_save(self) -> SaveOperation | None:
        if not self._auto_save_path:
            return None
        path = self._auto_save_path
        if not isinstance(self.store, JournalSnapshotStorePort):
            messages, meta = self._snapshot_for_save()
            return lambda: self.store.save(path, messages, meta=meta)

        with self._auto_save_lock:
            return self._prepare_journal_auto_save(path)

    def _mark_auto_save_rewrite(self, start: int) -> None:
        with self._auto_save_lock:
            previous = self._auto_save_rewrite_from
            self._auto_save_rewrite_from = start if previous is None else min(previous, start)
            self._auto_save_rewrite_revision += 1

    def _reserve_auto_save_sequence(self) -> int:
        self._auto_save_reserved_sequence = max(
            self._auto_save_reserved_sequence, self._auto_save_sequence,
        ) + 1
        return self._auto_save_reserved_sequence

    def _prepare_journal_auto_save(self, path: str) -> SaveOperation:
        if self._auto_save_conflict is not None:
            raise SnapshotSequenceConflict(self._auto_save_conflict)
        preceding_write_pending = self._auto_save_reserved_sequence > self._auto_save_sequence
        sequence = self._reserve_auto_save_sequence()
        message_count = len(self.state.messages)
        # A pending full checkpoint may shorten the base before this delta
        # reaches storage. Freeze its complete replacement on the event loop.
        replace_from = 0 if preceding_write_pending else min(self._auto_save_message_count, message_count)
        if replace_from:
            # The run loop can fold steering into the most recent persisted
            # user message, so retain one-message overlap without re-copying
            # the complete transcript.
            replace_from -= 1
        rewrite_revision = self._auto_save_rewrite_revision
        if self._auto_save_rewrite_from is not None:
            replace_from = min(replace_from, self._auto_save_rewrite_from)
        has_native_history = self.state.anthropic_history is not None
        track_messages = self._auto_save_messages is not None or has_native_history
        stored_messages = self._auto_save_messages or []
        if track_messages:
            # Native history references resolve against the last committed transcript.
            replace_from = min(replace_from, len(stored_messages))
            if replace_from:
                current_messages = self.state.enriched_messages()
                for index in range(replace_from):
                    if not same_snapshot_value(current_messages[index], stored_messages[index]):
                        replace_from = index
                        break
        # A full native rewrite can exceed the journal's remaining capacity.
        replacement_store = None
        if (
            has_native_history and replace_from == 0
            and (preceding_write_pending or self._auto_save_message_count > 0)
            and isinstance(self.store, SnapshotReplacementStorePort)
        ):
            replacement_store = self.store
        messages, meta = self._snapshot_for_save(replace_from)
        if self._auto_save_export_source_sequence is not None:
            meta[_AUTOSAVE_EXPORT_SOURCE_SEQUENCE] = self._auto_save_export_source_sequence
        tracked_messages = [*stored_messages[:replace_from], *messages] if track_messages else None
        current_seen_hashes = set(self.state.turn.seen_result_hashes)
        seen_hashes_reset = preceding_write_pending or not self._auto_save_seen_result_hashes.issubset(
            current_seen_hashes
        )
        seen_hashes_added = sorted(
            current_seen_hashes
            if seen_hashes_reset
            else current_seen_hashes - self._auto_save_seen_result_hashes
        )
        checkpoint_messages = None
        if replacement_store is not None or sequence >= self._next_auto_save_checkpoint:
            checkpoint_messages = tracked_messages
            if checkpoint_messages is None:
                checkpoint_messages = copy.deepcopy(self.state.enriched_messages())

        def advance_cursor() -> None:
            self._auto_save_sequence = sequence
            self._auto_save_message_count = message_count
            self._auto_save_messages = tracked_messages
            if self._auto_save_rewrite_revision == rewrite_revision:
                self._auto_save_rewrite_from = None
            self._auto_save_seen_result_hashes = current_seen_hashes

        def write_checkpoint(full_messages: list[dict]) -> tuple[bool, Exception | None]:
            publication = _CheckpointPublication(path)
            try:
                token = _checkpoint_publication.set(publication)
                try:
                    self.store.checkpoint_snapshot(path, full_messages, meta=meta, sequence=sequence)
                finally:
                    _checkpoint_publication.reset(token)
            except (OSError, SnapshotCapacityError) as checkpoint_error:
                if replacement_store is None:
                    logger.warning("session checkpoint deferred after durable autosave: %s", checkpoint_error)
                    return False, None
                if publication.synced:
                    return False, checkpoint_error
                try:
                    saved = replacement_store.append_snapshot_replacement(
                        path,
                        full_messages,
                        meta=meta,
                        sequence=sequence,
                        reject_conflicts=True,
                    )
                except SnapshotSequenceConflict:
                    raise
                except Exception as journal_error:
                    raise checkpoint_error from journal_error
                if not saved:
                    raise
                return False, None
            return True, None

        def persist() -> Exception | None:
            if replacement_store is None:
                self.store.append_snapshot_delta(
                    path,
                    sequence=sequence,
                    replace_from=replace_from,
                    messages=messages,
                    meta=meta,
                    seen_result_hashes_reset=seen_hashes_reset,
                    seen_result_hashes_added=seen_hashes_added,
                )
                with self._auto_save_lock:
                    if sequence <= self._auto_save_sequence:
                        return
                    # The fsync'd append survives a failed base rewrite.
                    advance_cursor()
            if checkpoint_messages is not None:
                with self._auto_save_checkpoint_lock:
                    with self._auto_save_lock:
                        if sequence < self._auto_save_sequence:
                            return
                    try:
                        compacted, compaction_error = write_checkpoint(checkpoint_messages)
                    except SnapshotSequenceConflict as conflict:
                        if replacement_store is not None:
                            # A later cursor from this stale session still refers to the same old base.
                            with self._auto_save_lock:
                                self._auto_save_conflict = str(conflict)
                        raise
                    with self._auto_save_lock:
                        if replacement_store is not None:
                            advance_cursor()
                        if compacted:
                            self._next_auto_save_checkpoint = 1 << sequence.bit_length()
                    return compaction_error
            return None

        def persist_incrementally() -> Exception | None:
            with self._auto_save_lock:
                preceding_checkpoint_pending = any(
                    pending < sequence for pending in self._auto_save_pending_checkpoints
                )
            if preceding_checkpoint_pending:
                # Only a persistence worker waits for disk I/O. An older
                # already-running append remains free to finish behind the
                # newer manual checkpoint and will be skipped on replay.
                with self._auto_save_checkpoint_lock:
                    return persist()
            return persist()

        return persist_incrementally

    def enqueue_auto_save(self) -> asyncio.Task[None] | None:
        if self._auto_save_subscriber is None:
            return None
        if self._autosave_acquisition is not None:
            # Turn admission validates the writer on a worker and keeps it
            # through pending subscriber saves.
            return self._auto_save_subscriber.enqueue(after=self._autosave_acquisition)
        with self._autosave_access(self._auto_save_path, settle=True, require_current=True):
            return self._auto_save_subscriber.enqueue()

    def enqueue_background_auto_save(self) -> asyncio.Task[None] | None:
        """Queue a save with writer admission handled in the background."""
        subscriber = self._auto_save_subscriber
        if subscriber is None:
            return None
        if self._autosave_acquisition is not None:
            return subscriber.enqueue(after=self._autosave_acquisition)
        path = self._auto_save_path
        if not path or not isinstance(self.store, AutosaveOwnershipStorePort):
            return subscriber.enqueue()
        admission = self._background_autosave_acquisition
        if admission is None or admission.done():
            access = self._autosave_access(path, settle=True, require_current=True)
            loop = asyncio.get_running_loop()
            contended = self._background_autosave_contended = loop.create_future()

            def report_contention(blocked: bool) -> None:
                if not contended.done():
                    contended.set_result(blocked)

            async def admit() -> None:
                token = _autosave_journal_contention.set(lambda: loop.call_soon_threadsafe(report_contention, True))
                try:
                    await await_owned_operation(asyncio.to_thread(access.__enter__))
                    access.__exit__(None, None, None)
                finally:
                    _autosave_journal_contention.reset(token)
                    report_contention(False)

            admission = self._background_autosave_acquisition = asyncio.create_task(admit())
            admission.add_done_callback(consume_task_result)
        return subscriber.enqueue(after=admission)

    async def contended_autosave_admission(self) -> asyncio.Task[None] | None:
        admission = self._background_autosave_acquisition
        contended = self._background_autosave_contended
        if admission is not None and not admission.done() and contended is not None:
            await asyncio.wait({admission, contended}, return_when=asyncio.FIRST_COMPLETED)
            if not admission.done() and contended.done() and contended.result():
                return admission
        return None

    async def _checkpoint_provider_retry_usage(self) -> bool:
        return await self._checkpoint_autosave("provider retry usage")

    async def _checkpoint_tool_step(self, event: SessionEvent) -> None:
        subscriber = self._auto_save_subscriber
        if subscriber is None:
            return
        outcome = await subscriber.wait_for_step_save(event)
        if isinstance(outcome, Exception):
            raise RuntimeError(_TOOL_STEP_SAVE_FAILED) from outcome
        if not outcome:
            raise RuntimeError(_TOOL_STEP_SAVE_MISSING)

    async def _checkpoint_autosave(self, description: str, *, finish_on_cancel: bool = False) -> bool:
        subscriber = self._auto_save_subscriber
        if subscriber is None:
            return False
        with self._autosave_access(self._auto_save_path, settle=True, require_current=True):
            owner, result = subscriber.enqueue_with_result()
        if finish_on_cancel:
            await await_owned_operation(owner, propagate_cancellation=True)
        else:
            await asyncio.shield(owner)
        outcome = result.result()
        if isinstance(outcome, Exception):
            raise RuntimeError(f"{description} could not be persisted") from outcome
        return outcome

    def _track_tool_results(self, completed_results: list[dict]) -> None:
        pending = [
            {"role": "tool", "tool_call_id": row.tool_call_id, "content": row.result or ""}
            for row in self.state.pending_events.rows.values() if row.status is not RowStatus.PENDING
        ]
        # Keep the live batch visible to snapshots before its results reach the transcript.
        self._loop_checkpoint_prefix = pending
        self._loop_checkpoint_results = completed_results
        self._loop_checkpoint_step = self.state.step_count

    async def _checkpoint_loop_reservation(self, completed_results: list[dict]) -> None:
        """Persist a consumed extra dispatch through the existing save owner."""
        if self._auto_save_path is None:
            return
        self._track_tool_results(completed_results)
        if not await self._checkpoint_autosave("loop retry reservation", finish_on_cancel=True):
            await await_owned_operation(
                asyncio.to_thread(self.save, self._auto_save_path), propagate_cancellation=True,
            )

    def _auto_save(self) -> None:
        if self._auto_save_path:
            self.save(self._auto_save_path)

def _acquire_autosave_writer(
    store: AutosaveOwnershipStorePort, path: str, expected_sequence: int | None = None,
) -> Callable[[], None]:
    release = store.try_autosave_lock(path, expected_sequence=expected_sequence)
    if release is None:
        raise SessionBusyError(f"autosave has an active writer: {path}")
    return release

def _read_session_snapshot(
    store: SessionStorePort, path: str, system_prompt: str,
) -> dict[str, Any]:
    if isinstance(store, SnapshotStorePort):
        return store.load_snapshot(path, system_prompt)
    return {"messages": store.load_messages(path, system_prompt)}

def _snapshot_turn_needs_continuation(
    messages: list[dict[str, Any]], *, wind_down_pending: bool,
) -> bool:
    has_later_input = False
    for message in reversed(messages):
        role = message.get("role")
        if role == "tool":
            return True
        if role == "assistant":
            # A text-only answer can be saved by its observer before the phase reaches DONE.
            return has_later_input or bool(message.get("tool_calls"))
        if role == "user" or (role == "system" and wind_down_pending):
            has_later_input = True
    return False

def _snapshot_extends_completed_transcript(
    previous: dict[str, Any], messages: list[dict[str, Any]], meta: dict[str, Any],
) -> bool:
    previous_messages = previous["messages"]
    previous_state = previous.get("session_state")
    if not isinstance(previous_state, dict) or previous_state.get("phase") != SessionPhase.DONE.value:
        return False
    # Accepted work may only exist in persisted runtime state until delivery.
    if (
        previous.get("pending_messages")
        or previous_state.get("pending_external_user_turn")
        or previous_state.get("pending_events")
        or previous_state.get("loop_checkpoint_results")
        or previous_state.get("submitted_summary") is not None
    ):
        return False
    state = meta["session_state"]
    return (
        len(previous_messages) < len(messages)
        and same_snapshot_value(previous_messages, messages[:len(previous_messages)])
        and all(
            _snapshot_nonnegative_int(previous_state.get(key)) <= state[key]
            for key in ("step_count", "used_tokens")
        )
    )

def _bind_snapshot_path(store: SessionStorePort, path: str) -> str:
    bind = getattr(store, "bind_snapshot_path", None)
    return bind(path) if callable(bind) else path

def _same_snapshot_path(left: str | None, right: str | None) -> bool:
    if left is None or right is None:
        return False
    return os.path.normcase(os.path.abspath(os.fspath(left))) == os.path.normcase(
        os.path.abspath(os.fspath(right))
    )

__all__ = [
    "Session",
    "SessionRuntime",
]
