"""Register, spawn, drive and wake agents for the passive scheduler.

``LifecycleMixin`` uses ``Scheduler`` state to route completed children
into their parents' pending rows and resume suspended sessions.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import re
import time
from typing import Any

from opencollab.application._session_run_shared import (
    _FILTERED_OUTPUT_REASON,
    _TRUNCATED_OUTPUT_REASON,
    _last_assistant_answer,
)
from opencollab.application.ports import ProviderTerminalEventError
from opencollab.application.provider_failure import provider_http_failure_metadata
from opencollab.application.scheduler_types import LaunchSpec
from opencollab.domain.identity import role_collision_key, validate_role_identity
from opencollab.domain.pending import PendingRowError, RowStatus
from opencollab.domain.scheduler import SessionControlBlock
from opencollab.domain.session import SessionPhase

logger = logging.getLogger(__name__)

class _SerializedTurn:
    """One driver's ownership of the team lock, including review suspension."""

    def __init__(self, lock: asyncio.Lock, aid: int):
        self.lock = lock
        self.aid = aid
        self.driver = asyncio.current_task()
        self.held = False

    async def acquire(self) -> None:
        await self.lock.acquire()
        self.held = True

    def release(self) -> None:
        if self.held:
            self.held = False
            self.lock.release()

class LifecycleMixin:
    """Spawn, drive, finalize, and wake agents in the delegation tree."""

    def register_lead(self, session: Any) -> int:
        """Register an already-built session as agent 0 (aid=0).

        Low-level primitive: assigns aid, schedules a fresh IDLE session, adds
        the SCB, and stores the lead handle. A restored durable phase is kept so
        AWAITING_EVENTS rows can drain before the next user turn.
        """
        session.agent.name = validate_role_identity(session.agent.name)
        aid = self.table.allocate_aid()
        session.state.aid = aid
        scb = SessionControlBlock(
            aid=aid,
            parent_aid=None,
            agent=session.agent,
            state=session.state,
        )
        self.table.add(scb)
        self._sessions[aid] = session
        self._lead_session = session
        # New and restored instances initialize once when their driver first runs.
        self._lead_start_pending = True
        self._restore_message_inbox(aid, session.state)
        # Book agent 0's own share of the pool so the first child is granted
        # from what is left after it.
        self._seed_entry_lease()
        self._write_manifest()
        return aid

    def create_init_process(self, launch: LaunchSpec) -> int:
        """Build, launch and register agent 0 through the session factory.

        The factory receives agent 0's spendable budget, including its per-agent
        cap on a declared roster, because the session displays that allowance
        to the model on every turn.
        """
        session = self._session_factory.create_lead_session(
            scheduler=self,
            launch=launch,
            budget=self._entry_start_budget(),
        )
        session.apply_launch(launch)
        return self.register_lead(session)

    async def spawn(
        self,
        parent_aid: int,
        role: str,
        task: str,
        context: str = "",
        tool_call_id: str | None = None,
        *,
        review_source_aid: int | None = None,
    ) -> int:
        """Non-blocking spawn. Creates SCB, builds session, starts task. Returns aid.

        When ``tool_call_id`` is given (a deferred ``spawn_agent`` tool call),
        the (parent, tool_call_id) origin is recorded so the child's completion
        fills the parent's pending row and re-activates it. Without it the spawn
        is fire-and-forget (the result lives only in the child's SCB).

        Raises ``PermissionError`` if the team topology forbids ``parent_aid``'s
        role from spawning ``role``; the tool executor turns that into a tool
        result so the parent's run loop continues uninterrupted.

        Raises ``TeamPrebuiltError`` when the scheduler runs a prebuilt team: the
        roster is then an input to the run, not an outcome of it, so no agent may
        be added to it. The attempt itself is recorded before the refusal is
        raised — see ``_refuse_spawn_when_prebuilt``.
        """
        if self._shutting_down:
            raise RuntimeError("Cannot spawn agent: scheduler is shutting down.")
        if self.table.get(parent_aid) is None or parent_aid not in self._sessions:
            raise ValueError(f"Cannot spawn agent: no parent with aid {parent_aid}.")
        role = validate_role_identity(role)
        # Record declared and undeclared role refusals before topology validation.
        self._refuse_spawn_when_prebuilt(parent_aid, role, task, context)
        self._check_topology(parent_aid, role, verb="spawn")
        review_source = None
        if review_source_aid is not None:
            if isinstance(review_source_aid, bool) or not isinstance(review_source_aid, int):
                raise ValueError("review source must be this parent's completed coder")
            source = self.table.get(review_source_aid)
            if (
                role_collision_key(role) != "reviewer"
                or source is None
                or source.parent_aid != parent_aid
                or role_collision_key(source.agent.name) != "coder"
                or source.state.phase is not SessionPhase.DONE
            ):
                raise ValueError("review source must be this parent's completed coder")
            review_source = getattr(self._sessions.get(review_source_aid), "env", None)
        aid = self.table.allocate_aid()
        startup_task = asyncio.current_task()
        if startup_task is not None:
            self._startup_tasks[aid] = startup_task
        if tool_call_id is not None:
            self._startup_origin[aid] = (parent_aid, tool_call_id)
        env: Any | None = None
        parent_lease: tuple[int, int] | None = None
        # Reserve identity and budget before the first await to prevent duplicate
        # spawns and pool oversubscription. Until the driver starts, failures here
        # must release both reservations because no driver exists to release them.
        try:
            # Compare-and-set before any await makes delegated-work reservation atomic.
            self._reserve_inflight(aid, parent_aid, role, task, context)
            # ``spawn`` runs after the parent's current model generation has
            # completed. Return the parent's unused turn lease before granting
            # children; the parent will acquire a fresh lease when the complete
            # pending batch wakes it for its next generation.
            parent_driver = self._tasks.get(parent_aid)
            parent_scb = self.table.get(parent_aid)
            if (
                parent_driver is not None
                and not parent_driver.done()
                and parent_scb is not None
                and (
                    parent_driver is asyncio.current_task()
                    or parent_scb.state.phase is SessionPhase.EXECUTING_TOOLS
                )
            ):
                parent_lease = self._release_turn_lease(parent_aid)
                if parent_lease is not None:
                    self._track_review_parent_lease_release(parent_aid, 1)
            budget = self._reserve_child_budget(aid, role)
            if budget <= 0:
                raise RuntimeError(
                    "Cannot spawn agent: team token budget is fully allocated."
                )

            source = review_source
            if source is None and getattr(self._worktree_pool, "inherit_parent_environment", False) is True:
                source = self._sessions[parent_aid].env
            env = (
                await self._worktree_pool.acquire(role, source=source)
                if source is not None
                else await self._worktree_pool.acquire(role)
            )
            self._startup_envs[aid] = env
            if self._shutting_down:
                raise RuntimeError("Cannot spawn agent: scheduler is shutting down.")

            # The factory seeds the first TASK-layer message with the rest of startup context.
            session = self._session_factory.build_spawn_session(
                role=role,
                env=env,
                budget=budget,
                aid=aid,
                scheduler=self,
                task=task,
                context=context,
            )
            session.agent.name = role

            scb = SessionControlBlock(
                aid=aid,
                parent_aid=parent_aid,
                agent=session.agent,
                state=session.state,
            )
            self.table.add(scb)
            self._sessions[aid] = session
            if tool_call_id is not None:
                self._spawn_origin[aid] = (parent_aid, tool_call_id)
                self._startup_origin.pop(aid, None)

            await self.emit_scheduler_event(
                self._events.agent_spawned(aid, parent_aid, role, task)
            )
            if self._shutting_down:
                raise RuntimeError("Cannot spawn agent: scheduler is shutting down.")

            # Start async task. Once this succeeds, _drive_agent owns the
            # reservation release — must be the last statement that can hand off
            # ownership, so the except below never double-releases on success.
            self._start_agent_task(aid, session)
            self._startup_tasks.pop(aid, None)
            self._startup_envs.pop(aid, None)
            self._startup_origin.pop(aid, None)
        except BaseException as exc:
            # Driver task was never scheduled, so nothing will release these.
            await self._rollback_failed_spawn(aid, env)
            if not self._shutting_down:
                self._restore_turn_lease(parent_aid, parent_lease)
                if parent_lease is not None:
                    self._track_review_parent_lease_release(parent_aid, -1)
            if isinstance(exc, asyncio.CancelledError) and tool_call_id is not None:
                await self._fail_cancelled_origin(
                    parent_aid,
                    tool_call_id,
                    "agent spawn cancelled before startup completed",
                )
            raise

        self._write_manifest()
        self._autosave_session(parent_aid)
        return aid

    async def _rollback_failed_spawn(self, aid: int, env: Any | None) -> None:
        """Undo every side effect created before a child driver task exists."""
        self._release_leases(aid)
        self.table.entries.pop(aid, None)
        self._sessions.pop(aid, None)
        self._spawn_origin.pop(aid, None)
        self._startup_tasks.pop(aid, None)
        self._startup_envs.pop(aid, None)
        self._startup_origin.pop(aid, None)
        self._tasks.pop(aid, None)
        self._locks.pop(aid, None)
        self._run_locks.pop(aid, None)
        self._message_inbox.pop(aid, None)

        if env is None:
            return
        try:
            await self._worktree_pool.release_env(env)
        except Exception as exc:
            logger.error("failed-spawn environment cleanup failed for aid %s: %s", aid, exc)

    async def _fail_cancelled_origin(
        self, parent_aid: int, tool_call_id: str, reason: str
    ) -> None:
        """Resolve a pre-driver cancellation when its pending row already exists."""
        parent = self.table.get(parent_aid)
        if parent is None or tool_call_id not in parent.state.pending_events.rows:
            return
        try:
            await self._wake(
                parent_aid,
                tool_call_id,
                f"Error: {reason}",
                RowStatus.FAILED,
            )
        except PendingRowError:
            logger.error(
                "cancelled spawn could not fail pending row %s on parent %s",
                tool_call_id,
                parent_aid,
            )

    def _release_leases(self, aid: int) -> None:
        """Clear terminal dedup state; retain budget while late provider work drains."""
        self._clear_inflight(aid)
        if not self._defer_budget_lease_for_provider_cleanup(aid):
            self._release_turn_lease(aid)

    def _start_agent_task(
        self, aid: int, session: Any, *, resumed: bool = False
    ) -> asyncio.Task[None]:
        """Start and track one driver, reaping its references when it settles."""
        task = asyncio.create_task(self._drive_agent(aid, session, resumed=resumed))
        self._tasks[aid] = task
        task.add_done_callback(
            lambda finished, owned_aid=aid: self._agent_task_done(
                owned_aid,
                finished,
            )
        )
        return task

    def _agent_task_done(self, aid: int, task: asyncio.Task[None]) -> None:
        """Consume a finished driver and release only its own registry entry."""
        if self._tasks.get(aid) is task:
            self._tasks.pop(aid, None)
        # During cleanup the committed-delivery marker must survive until
        # _finalize_cleanup_failure has observed it. Normal completion has no
        # later writer that can overwrite the already-filled parent row.
        if not self._shutting_down:
            self._delivery_committed.discard(aid)
        scb = self.table.get(aid)
        if scb is not None and scb.state.phase.is_terminal():
            self._turn_started_at.pop(aid, None)
            if not self._shutting_down:
                self._write_manifest()
        try:
            task.result()
        except asyncio.CancelledError:
            logger.debug("background task for aid %s was cancelled", aid)
        except Exception as exc:
            logger.error("background task for aid %s failed: %s", aid, exc)

    @contextlib.asynccontextmanager
    async def _turn_gate(self, aid: int = -1):
        """The team-wide turn gate every driver runs its loop inside.

        Serialized teams share one lock for model/tool execution. A session
        releases it when suspending on ``AWAITING_EVENTS`` or waiting for a
        synchronous review, allowing its children to run. A review's parent
        reacquires the same lock before continuing its model/tool work.
        Concurrent teams retain per-aid ordering. The lock is created on first use.
        """
        if not self._serialize_turns:
            yield
            return
        if self._turn_gate_lock is None:
            self._turn_gate_lock = asyncio.Lock()
        turn = _SerializedTurn(self._turn_gate_lock, aid)
        await turn.acquire()
        token = self._serialized_turn.set(turn)
        try:
            yield
        finally:
            turn.release()
            self._serialized_turn.reset(token)

    @contextlib.asynccontextmanager
    async def _suspend_review_turn(self, parent_aid: int):
        """Yield the current driver's execution lock while its review runs.

        The tool task inherits the holder through its context, but only the
        still-tracked parent driver may yield it. Ordinary tool failures resume
        under the lock because the executor turns those failures into text and
        continues the parent. Cancellation exits without waiting to reacquire.
        """
        turn = self._serialized_turn.get()
        if (
            turn is None
            or turn.aid != parent_aid
            or self._tasks.get(parent_aid) is not turn.driver
            or not turn.held
        ):
            yield
            return

        turn.release()
        cancelled = False
        try:
            yield
        except asyncio.CancelledError:
            cancelled = True
            raise
        finally:
            if (
                not cancelled
                and not self._shutting_down
                and self._tasks.get(parent_aid) is turn.driver
            ):
                self._turn_waiters.add(parent_aid)
                try:
                    await turn.acquire()
                    self._turn_waiters.discard(parent_aid)
                    await self.snapshot_delivery_tree("turn_start", aid=parent_aid)
                finally:
                    self._turn_waiters.discard(parent_aid)

    def _remember_completed_public_turn_answer(
        self, scb: SessionControlBlock, *, checkpoint_failed: bool = False,
    ) -> None:
        if scb.aid not in self._completed_public_turn_answers:
            return
        answer = _last_assistant_answer(
            scb.state.messages, scb.state.completed_turn_start_message_index, include_tool_call_text=False,
        )
        if answer or (checkpoint_failed and self._completed_public_turn_answers[scb.aid] is None):
            self._completed_public_turn_answers[scb.aid] = answer

    async def _drive_agent(self, aid: int, session: Any, *, resumed: bool = False) -> None:
        """Run a session's loop once and finalize.

        The loop returns either suspended on ``AWAITING_EVENTS`` (the session
        spawned its own children — leave it; a child wake re-enters here later)
        or terminal. A DONE terminal emits ``agent_completed``; STOPPED/ERROR
        terminals emit ``agent_failed``. If the session was itself a deferred
        child, its outcome fills the parent's pending row and re-activates the
        parent. Used for both the initial run and every event-driven resume, at
        any depth of the delegation tree.
        """
        scb = self.table.get(aid)
        if scb is None:
            return

        scb.answer = None
        scb.provider_error_code = None
        scb.provider_status_code = None
        start = self._turn_started_at.setdefault(aid, time.monotonic())
        run_started_at: float | None = None

        try:
            if resumed:
                await self._safe_emit_scheduler_event(
                    self._events.agent_resumed(aid, self._role_of(aid))
                )
            cancel_event = self._turn_cancel_events.get(aid)
            if self._serialize_turns:
                self._turn_waiters.add(aid)
            try:
                async with self._turn_gate(aid):
                    self._turn_waiters.discard(aid)
                    if aid == 0 and self._lead_start_pending:
                        self._lead_start_pending = False
                        pending = scb.state.pending_external_user_turn
                        initial_task = str(pending.get("content", "")) if pending is not None else ""
                        await self._safe_emit_scheduler_event(
                            self._events.agent_spawned(aid, None, scb.agent.name, initial_task)
                        )
                    await self.snapshot_delivery_tree("turn_start", aid=aid)
                    run_started_at = time.monotonic()
                    result = (
                        await session.run_loop(cancel_event)
                        if cancel_event is not None
                        else await session.run_loop()
                    )
            finally:
                self._turn_waiters.discard(aid)
        except asyncio.CancelledError:
            self._release_leases(aid)
            reason = "Error: agent cancelled before completing delegated work"
            self._record_agent_cancellation(scb, reason)
            if self._shutting_down:
                await self._recover_interrupted_entry_changes(aid, session)
            try:
                await self.emit_scheduler_event(
                    self._events.agent_cancelled(aid, scb.agent.name)
                )
            except Exception as event_exc:
                logger.error(
                    "agent_cancelled event failed for aid %s: %s", aid, event_exc
                )
            await self._deliver_to_parent(aid, reason, RowStatus.FAILED, error=reason)
            if not self._shutting_down:
                await self._drain_message_inbox(aid, allow_current_task=True)
                await self._drain_ready_message_inboxes()
                await self._drain_own_inbox_late(aid)
            raise
        except Exception as exc:
            self._release_leases(aid)
            if isinstance(exc, ProviderTerminalEventError):
                code = exc.code
                if isinstance(code, str) and re.fullmatch(r"[\w.-]{1,128}", code):
                    scb.provider_error_code = code
                status_code = getattr(exc, "status_code", None)
                if type(status_code) is int:
                    scb.provider_status_code = status_code
            else:
                scb.provider_status_code, scb.provider_error_code = provider_http_failure_metadata(exc)
            terminal_reason = f"{type(exc).__name__}: {exc}"
            phase = scb.state.phase
            checkpoint_failed = any(exc is error for error in getattr(session, "persistence_errors", ()))
            stop_reason = scb.state.terminal_reason if phase is SessionPhase.STOPPED else None
            reply_finished = phase is SessionPhase.DONE or stop_reason == _TRUNCATED_OUTPUT_REASON
            if reply_finished or stop_reason == _FILTERED_OUTPUT_REASON:
                self._remember_completed_public_turn_answer(scb, checkpoint_failed=checkpoint_failed)
            if phase is not SessionPhase.DONE and not checkpoint_failed:
                terminal_reason = scb.state.terminal_reason or terminal_reason
            scb.state.fail(terminal_reason)
            reason = f"Error: {terminal_reason}"
            failure_result = reason
            if (
                checkpoint_failed and reply_finished
                and scb.parent_aid is not None and run_started_at is not None
                and not self._discard_shutdown_result(aid)
            ):
                completed = getattr(getattr(session, "runner", None), "_completed_turn_output", None)
                if completed is not None and completed[0] >= run_started_at:
                    failure_result = f"{reason}\n\n[Partial response]\n{completed[1]}"
            result = await self._append_partial_worktree_diff(aid, scb, session, failure_result)
            scb.result = result
            try:
                await self.emit_scheduler_event(
                    self._events.agent_failed(aid, scb.agent.name, terminal_reason)
                )
            except Exception as event_exc:
                logger.error(
                    "agent_failed event failed for aid %s: %s", aid, event_exc
                )
            await self._deliver_to_parent(aid, result, RowStatus.FAILED, error=reason)
            await self._drain_message_inbox(aid, allow_current_task=True)
            await self._drain_ready_message_inboxes()
            await self._drain_own_inbox_late(aid)
            return

        # A cancellation-resistant provider/session can outlive the scheduler's
        # bounded teardown. Cleanup has already revoked its environment and
        # assigned a failure terminal; discard any late return before it can
        # overwrite that state or publish a successful completion.
        if self._discard_shutdown_result(aid):
            self._finalize_cleanup_failure(aid)
            await self._recover_interrupted_entry_changes(aid, session)
            return

        scb.result = result

        # Suspended on its own deferred work — not finished. A child's wake will
        # re-enter _drive_agent and finalize once it reaches a terminal phase.
        # The reservation stays held: the task is still genuinely in flight.
        if scb.state.phase is SessionPhase.AWAITING_EVENTS:
            return

        # Release single-flight; late provider usage can keep budget reserved.
        self._release_leases(aid)

        terminal_failure = self._terminal_failure_result(scb, result)
        if terminal_failure is not None:
            partial_response = ""
            if scb.state.terminal_reason == _FILTERED_OUTPUT_REASON:
                partial_response = result
            elif scb.state.terminal_reason == _TRUNCATED_OUTPUT_REASON:
                partial_response = _last_assistant_answer(
                    scb.state.messages, scb.state.completed_turn_start_message_index,
                )
            failure_result = terminal_failure
            if partial_response:
                failure_result = f"{terminal_failure}\n\n[Partial response]\n{partial_response}"
            result = await self._append_partial_worktree_diff(aid, scb, session, failure_result)
            scb.result = result
            await self._safe_emit_scheduler_event(
                self._events.agent_failed(aid, scb.agent.name, terminal_failure)
            )
            await self._deliver_to_parent(
                aid,
                result,
                RowStatus.FAILED,
                error=terminal_failure,
            )
            await self._drain_message_inbox(aid, allow_current_task=True)
            if not self._shutting_down:
                await self._drain_ready_message_inboxes()
            await self._drain_own_inbox_late(aid)
            return

        if scb.state.phase is SessionPhase.DONE:
            scb.answer = result
            self._remember_completed_public_turn_answer(scb)

        # A completed coding task still needs its patch evidence. Tracing and
        # event delivery are observational, but a missing diff is a technical
        # failure because the parent cannot verify what changed.
        env = getattr(session, "env", None)
        if env is not None:
            try:
                result = await self._append_worktree_diff(env, result, aid=aid, role=scb.agent.name)
            except Exception as exc:
                logger.error("worktree diff failed for aid %s: %s", aid, exc)
                scb.state.fail()
                result = f"Error: worktree diff extraction failed: {exc}"
                scb.result = result
                await self._safe_emit_scheduler_event(
                    self._events.agent_failed(aid, scb.agent.name, str(exc))
                )
                await self._deliver_to_parent(aid, result, RowStatus.FAILED, error=result)
                await self._drain_message_inbox(aid, allow_current_task=True)
                if not self._shutting_down:
                    await self._drain_ready_message_inboxes()
                await self._drain_own_inbox_late(aid)
                return

        if self._discard_shutdown_result(aid):
            self._finalize_cleanup_failure(aid)
            return

        # Store the same post-diff artifact that is delivered to the parent so
        # spawn_with_review gives the reviewer the actual implementation diff.
        scb.result = result

        latency = time.monotonic() - start

        if self._tracer:
            try:
                self._tracer.log_step(
                    step_type="agent_completed",
                    payload={"aid": aid, "role": scb.agent.name, "result_len": len(result)},
                    tokens=session.used_tokens,
                    latency=latency,
                )
            except Exception as exc:
                logger.error("agent_completed trace failed for aid %s: %s", aid, exc)

        try:
            await self.emit_scheduler_event(
                self._events.agent_completed(
                    aid, scb.parent_aid, scb.agent.name, latency, len(result)
                )
            )
        except Exception as exc:
            logger.error("agent_completed event failed for aid %s: %s", aid, exc)

        if self._discard_shutdown_result(aid):
            self._finalize_cleanup_failure(aid)
            return

        await self._deliver_to_parent(aid, result, RowStatus.DONE)
        await self._drain_message_inbox(aid, allow_current_task=True)
        if not self._shutting_down:
            await self._drain_ready_message_inboxes()
        await self._drain_own_inbox_late(aid)

    async def _drain_own_inbox_late(self, aid: int) -> None:
        """Deliver messages received while the driver awaited other inboxes.

        A sender leaves messages queued while this driver still runs. A final
        check after draining other agents starts the recipient's next turn.
        """
        if self._shutting_down or not self._message_inbox.get(aid):
            return
        await self._drain_message_inbox(aid, allow_current_task=True)

    async def _append_partial_worktree_diff(
        self, aid: int, scb: Any, session: Any, result: str,
    ) -> str:
        """Deliver available changes while retaining the original failure."""
        env = getattr(session, "env", None)
        if env is None:
            return result
        try:
            return await self._append_worktree_diff(env, result, aid=aid, role=scb.agent.name, partial=True)
        except Exception as exc:
            logger.error("partial worktree diff failed for aid %s: %s", aid, exc)
            return result + f"\n\n[Worktree diff extraction failed]\n{exc}"

    @staticmethod
    def _terminal_failure_result(scb: Any, result: str) -> str | None:
        phase = scb.state.phase
        if phase not in {SessionPhase.ERROR, SessionPhase.STOPPED}:
            return None
        disposition = "failed" if phase is SessionPhase.ERROR else "stopped"
        reason = scb.state.terminal_reason or result.strip() or phase.value
        return f"Error: agent {disposition}: {reason}"

    async def _deliver_to_parent(
        self,
        child_aid: int,
        result: str,
        status: RowStatus,
        *,
        error: str | None = None,
    ) -> None:
        """Route a finished child's result to the pending row that suspended its
        parent, then re-activate the parent. No-op for fire-and-forget spawns.
        """
        if status is RowStatus.FAILED:
            await self.notify_unanswered_senders(
                child_aid, error or result,
                partial_result=result if error is not None and result != error else None,
            )
        origin = self._spawn_origin.get(child_aid)
        if origin is None:
            return
        parent_aid, tool_call_id = origin
        try:
            await self._wake(
                parent_aid,
                tool_call_id,
                result,
                status,
                child_aid=child_aid,
                error=error,
            )
        except PendingRowError as exc:
            retry_tool_call_id = await self._recover_delivery_route(
                child_aid,
                parent_aid,
                exc,
            )
            if retry_tool_call_id is not None:
                try:
                    await self._wake(
                        parent_aid,
                        retry_tool_call_id,
                        result,
                        status,
                        child_aid=child_aid,
                        error=error,
                    )
                    return
                except PendingRowError as retry_exc:
                    # The unique row disappeared or changed between discovery
                    # and fill. Count that as the bounded final route failure.
                    exc = retry_exc
                    await self._recover_delivery_route(child_aid, parent_aid, retry_exc)
            # A misrouted completion must surface loudly, never silently succeed.
            logger.error("misrouted completion from child %s: %s", child_aid, exc)
            await self._safe_emit_scheduler_event(
                self._events.agent_failed(parent_aid, self._role_of(parent_aid), str(exc))
            )

    async def _recover_delivery_route(
        self,
        child_aid: int,
        parent_aid: int,
        cause: PendingRowError,
    ) -> str | None:
        """Route a unique child row or close the parent batch explicitly.

        A pending row is identified only by its ``ref`` pointing to the child;
        this never writes the child's result into an unrelated tool row.  The
        only safe recovery is a single such row.  Any other shape is terminal:
        atomically fail the parent's open batch so it cannot remain suspended
        waiting for a child whose completion no longer has a valid route.
        """
        parent_scb = self.table.get(parent_aid)
        parent_session = self._sessions.get(parent_aid)
        if parent_scb is None or parent_session is None:
            self._spawn_origin.pop(child_aid, None)
            return None

        lock = self._locks.setdefault(parent_aid, asyncio.Lock())
        should_resume = False
        async with lock:
            table = parent_scb.state.pending_events
            child_rows = [
                tool_call_id
                for tool_call_id, row in table.rows.items()
                if row.status is RowStatus.PENDING and row.ref == child_aid
            ]
            if len(child_rows) == 1:
                return child_rows[0]

            reason = f"Error: child completion routing failed: {cause}"
            # No unique target exists. This is a terminal parent-side routing
            # failure, not a child result for a different row: fail every open
            # row atomically so no producer-less PENDING row survives.
            for tool_call_id, row in tuple(table.rows.items()):
                if row.status is RowStatus.PENDING:
                    table.fill(
                        tool_call_id,
                        result=reason,
                        status=RowStatus.FAILED,
                        error=reason,
                    )
            self._spawn_origin.pop(child_aid, None)
            should_resume = self._resume_completed_parent_locked(parent_aid, parent_scb, parent_session)

        if should_resume:
            await self._safe_emit_scheduler_event(
                self._events.agent_resumed(parent_aid, self._role_of(parent_aid))
            )
        return None

    async def _wake(
        self,
        parent_aid: int,
        tool_call_id: str,
        result: str,
        status: RowStatus,
        *,
        child_aid: int | None = None,
        error: str | None = None,
    ) -> None:
        """Fill the parent's pending row and, if that completes the batch while
        the parent is suspended, create a resume task. Fill + completeness check
        + task creation run under one per-parent lock so concurrent child
        completions can never double-wake the parent. Raises ``PendingRowError``
        on an unknown/already-filled tool_call_id.
        """
        parent_scb = self.table.get(parent_aid)
        parent_session = self._sessions.get(parent_aid)
        if parent_scb is None or parent_session is None:
            if child_aid is not None:
                self._spawn_origin.pop(child_aid, None)
            return

        lock = self._locks.setdefault(parent_aid, asyncio.Lock())
        async with lock:
            table = parent_scb.state.pending_events
            cleanup_forced = False
            fill_error = error
            if child_aid is not None:
                child_scb = self.table.get(child_aid)
                cleanup_forced = self._discard_shutdown_result(child_aid)
                if cleanup_forced:
                    result = "Error: scheduler cleanup cancelled delegated work"
                    status = RowStatus.FAILED
                    fill_error = result
                    if child_scb is not None:
                        self._record_agent_cancellation(child_scb, result, reason=result)
            table.fill(
                tool_call_id,
                result=result,
                status=status,
                error=fill_error,
            )
            if child_aid is not None:
                self._spawn_origin.pop(child_aid, None)
                if not cleanup_forced:
                    self._delivery_committed.add(child_aid)
            self._autosave_session(parent_aid)
            should_resume = self._resume_completed_parent_locked(parent_aid, parent_scb, parent_session)

        if should_resume:
            await self._safe_emit_scheduler_event(
                self._events.agent_resumed(parent_aid, self._role_of(parent_aid))
            )

    def _record_agent_cancellation(
        self, scb: SessionControlBlock, result: str, *, reason: str | None = None,
    ) -> None:
        if scb.state.phase is SessionPhase.STOPPED and scb.aid in self._cancelled_turn_inbox_holds:
            return
        scb.state.cancel(reason)
        scb.result = result

    def _resume_completed_parent_locked(
        self,
        parent_aid: int,
        parent_scb: SessionControlBlock,
        parent_session: Any,
    ) -> bool:
        in_flight = self._tasks.get(parent_aid)
        if (
            self._shutting_down
            or parent_scb.state.phase is not SessionPhase.AWAITING_EVENTS
            or not parent_scb.state.pending_events.is_complete()
        ):
            return False
        if in_flight is None or in_flight.done():
            self._reserve_turn_lease(parent_aid)
            self._start_agent_task(parent_aid, parent_session)
            return True
        in_flight.add_done_callback(
            lambda finished: self._resume_after_parent_task(parent_aid, parent_session, finished)
        )
        return False

    def _resume_after_parent_task(
        self,
        parent_aid: int,
        parent_session: Any,
        finished_task: asyncio.Task,
    ) -> None:
        """Transfer ownership before a waiter can observe the completed driver."""
        parent_scb = self.table.get(parent_aid)
        if parent_scb is None:
            return
        current = self._tasks.get(parent_aid)
        no_active_replacement = (
            current is None or current is finished_task or current.done()
        )
        # A done callback runs this check and registration without yielding.
        # Duplicate callbacks see the replacement owner; event delivery belongs
        # to that driver's normal cancellation and cleanup lifecycle.
        if (
            not self._shutting_down
            and no_active_replacement
            and parent_scb.state.phase is SessionPhase.AWAITING_EVENTS
            and parent_scb.state.pending_events.is_complete()
        ):
            self._reserve_turn_lease(parent_aid)
            self._start_agent_task(parent_aid, parent_session, resumed=True)
