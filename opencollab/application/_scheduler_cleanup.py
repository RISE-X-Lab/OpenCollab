"""Bounded scheduler teardown and persistence finalization."""

from __future__ import annotations

import asyncio
import inspect
import logging
import math
from enum import Enum
from typing import Any

from opencollab.application._session_run_shared import _FILTERED_OUTPUT_REASON, _TRUNCATED_OUTPUT_REASON
from opencollab.application.async_timeout import await_owned_operation, consume_task_result
from opencollab.application.ports import RecoverableChangesPort
from opencollab.application.session_lifecycle import close_session_resources
from opencollab.domain.pending import PendingRowError, RowStatus
from opencollab.domain.session import SessionPhase

logger = logging.getLogger(__name__)
_CLEANUP_CANCELLED_WORK = "Error: scheduler cleanup cancelled delegated work"


class _CleanupTimeout(Enum):
    INHERIT = "inherit"

def _unique_task_owners(*groups: Any) -> list[tuple[int, asyncio.Task[Any]]]:
    owners: list[tuple[int, asyncio.Task[Any]]] = []
    seen: set[asyncio.Task[Any]] = set()
    for group in groups:
        for aid, task in group:
            if task not in seen:
                seen.add(task)
                owners.append((aid, task))
    return owners

class SchedulerCleanupMixin:
    def request_shutdown(self) -> None:
        if self._shutting_down:
            return
        self._shutting_down = True
        # A terminal reply can still own delivery and workspace changes.
        for aid, task in self._tasks.items():
            if aid == 0 or task.done():
                continue
            scb = self.table.get(aid)
            if scb is None:
                continue
            state = scb.state
            completed = state.phase is SessionPhase.DONE and state.completed_turn_start_message_index is not None
            provider_stopped = state.phase is SessionPhase.STOPPED and state.terminal_reason in {
                _FILTERED_OUTPUT_REASON, _TRUNCATED_OUTPUT_REASON,
            }
            if completed or provider_stopped:
                self._finishing_drivers[aid] = task

    def _discard_shutdown_result(self, aid: int) -> bool:
        return self._shutting_down and self._finishing_drivers.get(aid) is not asyncio.current_task()

    async def cleanup(
        self,
        *,
        cleanup_timeout: float | _CleanupTimeout = _CleanupTimeout.INHERIT,
    ) -> None:
        """Stop scheduler-owned work and persist one terminal snapshot."""
        timeout = self._validate_cleanup_timeout(
            self._cleanup_timeout if cleanup_timeout is _CleanupTimeout.INHERIT else cleanup_timeout
        )
        if self._cleanup_task is None:
            self._cleanup_task = asyncio.create_task(self._cleanup_impl(timeout=timeout))
        task = self._cleanup_task
        try:
            await await_owned_operation(task, propagate_cancellation=True)
        except BaseException:
            # Share one in-flight teardown across concurrent callers, but do not
            # permanently memoize a transient failure. Caller cancellation alone
            # is not a retry signal: await_owned_operation keeps the owner alive
            # and may re-raise cancellation after that owner succeeded.
            failed = task.done() and (
                task.cancelled() or task.exception() is not None
            )
            if failed and self._cleanup_task is task:
                self._cleanup_task = None
            raise

    @staticmethod
    def _validate_cleanup_timeout(value: object) -> float:
        try:
            timeout = float(value)
        except (TypeError, ValueError, OverflowError) as exc:
            raise ValueError("cleanup_timeout must be a finite number greater than zero") from exc
        if isinstance(value, bool) or not math.isfinite(timeout) or timeout <= 0:
            raise ValueError("cleanup_timeout must be a finite number greater than zero")
        return timeout

    async def _cleanup_impl(self, *, timeout: float) -> None:
        self.request_shutdown()
        failures: list[str] = []
        persistence_sessions = tuple(self._sessions.values())
        startup_aids = set(self._startup_tasks)
        origins = {**self._startup_origin, **self._spawn_origin}
        # A cancelled recovery waiter can mark its suspended turn stopped before teardown.
        suspended_aids = {
            aid for aid, scb in self.table.entries.items()
            if scb.state.phase is SessionPhase.AWAITING_EVENTS
            or (
                scb.state.phase is SessionPhase.STOPPED
                and scb.state.terminal_reason == _CLEANUP_CANCELLED_WORK
                and not scb.state.pending_events.is_empty()
            )
        }
        interrupted_deliveries = set(self._message_delivery_tasks)
        public_run_tasks = _unique_task_owners(
            ((aid, task) for task, aid in self._active_run_tasks.items()),
        )
        execution_tasks = _unique_task_owners(
            self._tasks.items(),
            self._startup_tasks.items(),
        )
        delivery_tasks = _unique_task_owners(
            self._message_delivery_tasks.items(),
            public_run_tasks,
        )
        tracked_tasks = _unique_task_owners(execution_tasks, delivery_tasks)
        running_execution = {
            (aid, task) for aid, task in execution_tasks if not task.done()
        }
        running_public_turns = {
            (aid, task) for aid, task in public_run_tasks if not task.done()
        }
        # Cleanup retries still own tasks that outlived the previous cancellation wait.
        all_tasks = {task for _aid, task in tracked_tasks} | self._pending_shutdown_tasks
        finishers = set(self._finishing_drivers.values())
        pending = {task for task in all_tasks if not task.done()}
        for task in pending - finishers:
            task.cancel()
        if pending:
            _done, pending = await asyncio.wait(pending, timeout=timeout)
        for task in all_tasks - pending:
            consume_task_result(task)
        for task in pending:
            task.add_done_callback(consume_task_result)

        pending_aids = {aid for aid, task in running_execution if task in pending and task not in finishers}
        environments_aborted = await self._abort_session_environments(
            pending_aids,
            timeout=timeout,
        )
        pending = {task for task in pending if not task.done()}
        self._pending_shutdown_tasks = pending
        publication = self._entry_patch_publication
        patch_pending = publication is not None and not publication.done()
        if patch_pending:
            # Repeated cleanup may cancel drivers, while patch publication owns its fallback.
            pending = pending | {publication}
        abort_owner = self._shutdown_environment_abort
        abort_pending = abort_owner is not None and not abort_owner.done()
        if abort_pending:
            pending = pending | {abort_owner}
        elif abort_owner is not None:
            environments_aborted = abort_owner.result()
        if pending:
            failures.append("execution tasks did not quiesce")
        if interrupted_deliveries:
            failures.append("message delivery was interrupted")
        if not environments_aborted:
            failures.append("session environment abort failed or timed out")

        for aid, task in running_execution:
            if task.cancelled() or task in pending or (task.done() and task.exception() is not None):
                self._finalize_cleanup_failure(aid, origin_override=origins.get(aid))
        for aid, _task in running_public_turns:
            self._finalize_cleanup_failure(aid)
        for aid in startup_aids:
            self._finalize_cleanup_failure(aid, origin_override=origins.get(aid))
            self.table.entries.pop(aid, None)
            self._sessions.pop(aid, None)
            self._locks.pop(aid, None)
            self._run_locks.pop(aid, None)
            self._message_inbox.pop(aid, None)

        # Suspended turns have no running driver for cleanup to cancel.
        # Settle them before saving so restore cannot resume a stopped turn.
        suspended = [
            (aid, scb) for aid, scb in self.table.entries.items()
            if scb.state.phase is SessionPhase.AWAITING_EVENTS
            or (aid in suspended_aids and not scb.state.pending_events.is_empty())
        ]
        for aid, _scb in suspended:
            self._finalize_cleanup_failure(aid, origin_override=origins.get(aid))
        if pending & finishers:
            # Leave the outstanding rows to the drivers that still own their replies.
            for aid, _scb in suspended:
                self._autosave_session(aid)
            self._write_manifest()
            if environments_aborted or abort_pending:
                self._continue_cleanup_after_turns(pending, timeout=timeout)
            raise RuntimeError("technical scheduler cleanup failed: " + "; ".join(failures))
        self._finishing_drivers.clear()

        for _aid, scb in suspended:
            state = scb.state
            pending_events = state.pending_events
            for tool_call_id, row in tuple(pending_events.rows.items()):
                if row.status is RowStatus.PENDING:
                    pending_events.fill(
                        tool_call_id, result=_CLEANUP_CANCELLED_WORK,
                        status=RowStatus.FAILED, error=_CLEANUP_CANCELLED_WORK,
                    )
            if state.submitted_summary is not None:
                for message in pending_events.ordered_results():
                    state.append_message(message)
                pending_events.clear()
                state.append_message({"role": "assistant", "content": state.submitted_summary})
            state.clear_active_turn()

        self._startup_tasks.clear()
        self._startup_envs.clear()
        self._startup_origin.clear()
        self._message_delivery_tasks.clear()
        self._active_run_tasks.clear()
        self._turn_lease.clear()
        self._lease_baseline.clear()
        self._inflight.clear()
        self._inflight_key_of.clear()
        self._delivery_committed.clear()
        self._tasks.clear()
        self._turn_started_at.clear()
        self._turn_cancel_events.clear()

        execution_settled = not pending and environments_aborted
        if execution_settled:
            persistence_quiesced = await self._settle_terminal_persistence(persistence_sessions, timeout=timeout)
        else:
            persistence_quiesced = await self._wait_for_session_persistence(
                persistence_sessions, timeout=timeout,
            )
            if persistence_quiesced:
                self._autosave_all_sessions()
                self._write_manifest()
                persistence_quiesced = await self._wait_for_session_persistence(
                    persistence_sessions, timeout=max(0.1, timeout),
                )
        persistence_errors = self._session_persistence_errors(persistence_sessions)
        if not persistence_quiesced:
            failures.append("session-owned tasks did not quiesce")
        if persistence_errors:
            failures.append("session persistence failed")

        close_task = self._session_close_task
        if close_task is None or (
            close_task.done()
            and (close_task.cancelled() or close_task.exception() is not None or not close_task.result()[0])
        ):
            async def close_resources() -> tuple[bool, list[BaseException]]:
                errors: list[BaseException] = []
                closed = await close_session_resources(
                    self._persistence_sessions(persistence_sessions), timeout=None, errors=errors,
                )
                return closed, errors

            close_task = asyncio.create_task(close_resources())
            self._session_close_task = close_task
            close_task.add_done_callback(consume_task_result)
        closed, _ = await asyncio.wait({close_task}, timeout=timeout)
        session_resources_closed, close_errors = close_task.result() if closed else (False, [])
        if not session_resources_closed:
            failures.append("session resource close failed or timed out")

        lifecycle_errors: list[BaseException] = []
        lifecycle_quiesced = True
        for description, resource in self._lifecycle_resources:
            if getattr(resource, "cleanup_quiesced", False) is True:
                continue
            lifecycle_quiesced = False
            failures.append(f"{description} did not quiesce")
            error = getattr(resource, "cleanup_error", None)
            if isinstance(error, BaseException):
                lifecycle_errors.append(error)

        if execution_settled and (not closed or not persistence_quiesced):
            self._continue_worktree_release(close_task, persistence_sessions, timeout=timeout)
        release_safe = execution_settled and persistence_quiesced and session_resources_closed and lifecycle_quiesced
        worktrees_released = release_safe and await self._release_worktree_pool_bounded(timeout=timeout)
        if not worktrees_released:
            failures.append(
                "worktree pool release failed or timed out"
                if release_safe
                else "worktree pool release skipped because owned work did not quiesce"
            )
        if failures:
            entry_pending = self.preserve_entry_changes and any(
                aid == 0 and task in pending for aid, task in running_execution
            )
            continuing_turn = (
                patch_pending or entry_pending or any(task in pending for _aid, task in running_public_turns)
            )
            if abort_pending or (environments_aborted and continuing_turn):
                self._continue_cleanup_after_turns(pending, timeout=timeout)
            failure = RuntimeError("technical scheduler cleanup failed: " + "; ".join(failures))
            if persistence_errors:
                raise failure from persistence_errors[0]
            if lifecycle_errors:
                raise failure from lifecycle_errors[0]
            if close_errors:
                raise failure from close_errors[0]
            raise failure

    def _continue_cleanup_after_turns(self, pending: set[asyncio.Future[object]], *, timeout: float) -> None:
        owner = self._deferred_turn_cleanup
        if owner is not None and not owner.done():
            return
        first_attempt = self._cleanup_task

        async def finish_cleanup() -> None:
            await asyncio.wait(pending)
            if first_attempt is not None:
                await asyncio.wait({first_attempt})
                if self._cleanup_task is first_attempt:
                    self._cleanup_task = None
            try:
                await self.cleanup(cleanup_timeout=timeout)
            except Exception:
                logger.exception("deferred scheduler cleanup failed")

        owner = asyncio.create_task(finish_cleanup())
        self._deferred_turn_cleanup = owner
        owner.add_done_callback(consume_task_result)

    def _persistence_sessions(self, initial: tuple[Any, ...]) -> tuple[Any, ...]:
        sessions: list[Any] = []
        seen: set[int] = set()
        for session in (*initial, *self._sessions.values()):
            if id(session) not in seen:
                seen.add(id(session))
                sessions.append(session)
        return tuple(sessions)

    def _continue_worktree_release(
        self, close_task: asyncio.Task[tuple[bool, list[BaseException]]], sessions: tuple[Any, ...], *, timeout: float,
    ) -> None:
        owner = self._deferred_worktree_release
        if owner is not None and not owner.done():
            return
        async def release_after_close() -> None:
            closed, _ = await asyncio.shield(close_task)
            if not closed:
                return
            while True:
                persistence = self._terminal_persistence_task
                if persistence is not None:
                    await asyncio.shield(persistence)
                await self._drain_session_persistence(sessions)
                if self._terminal_persistence_task is persistence:
                    break
            if all(getattr(resource, "cleanup_quiesced", False) is True for _, resource in self._lifecycle_resources):
                await self._release_worktree_pool_bounded(timeout=timeout)

        owner = asyncio.create_task(release_after_close())
        self._deferred_worktree_release = owner
        owner.add_done_callback(consume_task_result)

    async def _settle_terminal_persistence(self, sessions: tuple[Any, ...], *, timeout: float) -> bool:
        task = self._terminal_persistence_task
        if task is None or (task.done() and self._session_persistence_errors(sessions)):
            quiesced = await self._wait_for_session_persistence(sessions, timeout=timeout)

            async def persist() -> None:
                await self._drain_session_persistence(sessions)
                self._autosave_all_sessions()
                self._write_manifest()
                await self._drain_session_persistence(sessions)

            # One terminal write owns its completion even past the caller's wait.
            task = asyncio.create_task(persist())
            self._terminal_persistence_task = task
            task.add_done_callback(consume_task_result)
            if not quiesced:
                return False
        done, _ = await asyncio.wait({task}, timeout=max(0.1, timeout))
        if not done:
            return False
        task.result()
        return True

    async def _drain_session_persistence(self, sessions: tuple[Any, ...]) -> None:
        while tasks := self._pending_session_persistence_tasks(sessions):
            await asyncio.wait(tasks)

    def _pending_session_persistence_tasks(
        self,
        sessions: tuple[Any, ...],
    ) -> set[asyncio.Task[Any]]:
        current = asyncio.current_task()
        pending = {
            task
            for session in self._persistence_sessions(sessions)
            for task in getattr(session, "pending_cleanup_tasks", ())
            if isinstance(task, asyncio.Task) and not task.done() and task is not current
        }
        for subscriber in self._fallback_autosavers.values():
            pending.update(subscriber.pending_tasks)
        if self._manifest_subscriber is not None:
            pending.update(self._manifest_subscriber.pending_tasks)
        return pending

    async def _wait_for_session_persistence(
        self,
        sessions: tuple[Any, ...],
        *,
        timeout: float,
    ) -> bool:
        pending = self._pending_session_persistence_tasks(sessions)
        if not pending:
            return True
        _done, pending = await asyncio.wait(pending, timeout=timeout)
        if pending:
            for task in pending:
                task.cancel()
                task.add_done_callback(consume_task_result)
            return False
        for task in _done:
            consume_task_result(task)
        return True

    def _session_persistence_errors(
        self,
        sessions: tuple[Any, ...],
    ) -> tuple[Exception, ...]:
        errors = list(self._scheduler_persistence_errors)
        for session in self._persistence_sessions(sessions):
            errors.extend(
                error
                for error in getattr(session, "persistence_errors", ())
                if isinstance(error, Exception)
            )
        errors.extend(
            subscriber.last_error
            for subscriber in self._fallback_autosavers.values()
            if subscriber.last_error is not None
        )
        if self._manifest_subscriber is not None and self._manifest_subscriber.last_error is not None:
            errors.append(self._manifest_subscriber.last_error)
        return tuple(errors)

    def _finalize_cleanup_failure(
        self,
        aid: int,
        *,
        origin_override: tuple[int, str] | None = None,
    ) -> None:
        finisher = self._finishing_drivers.get(aid)
        if finisher is not None and not finisher.done():
            return
        reason = _CLEANUP_CANCELLED_WORK
        self._release_leases(aid)
        if aid in self._delivery_committed:
            return
        origin = self._spawn_origin.pop(aid, None) or self._startup_origin.pop(aid, None) or origin_override
        if origin is not None:
            parent_aid, tool_call_id = origin
            parent = self.table.get(parent_aid)
            if parent is not None and tool_call_id in parent.state.pending_events.rows:
                try:
                    parent.state.pending_events.fill(
                        tool_call_id,
                        result=reason,
                        status=RowStatus.FAILED,
                        error=reason,
                    )
                except PendingRowError:
                    logger.debug("cleanup could not fail pending row %s on aid %s", tool_call_id, parent_aid)
        scb = self.table.get(aid)
        if scb is not None:
            self._record_agent_cancellation(scb, reason, reason=reason)

    async def _abort_session_environments(self, aids: set[int], *, timeout: float) -> bool:
        owner = self._shutdown_environment_abort
        if owner is None:
            succeeded, tasks = self._request_environment_aborts(aids)
            if not self._finishing_drivers or not tasks:
                return await self._finish_environment_aborts(tasks, succeeded, timeout=timeout)
            # A shared checkout still belongs to its finalizer. Let the actual
            # abort owner finish and report its outcome after the bounded wait.
            owner = asyncio.create_task(self._finish_environment_aborts(tasks, succeeded, timeout=None))
            self._shutdown_environment_abort = owner
            owner.add_done_callback(consume_task_result)
        done, _ = await asyncio.wait({owner}, timeout=timeout)
        return bool(done) and owner.result()

    def _request_environment_aborts(self, aids: set[int]) -> tuple[bool, set[asyncio.Task[Any]]]:
        entry_environment = getattr(self._sessions.get(0), "env", None) if self.preserve_entry_changes else None
        finishing_environments = {
            id(getattr(self._sessions.get(aid), "env", None))
            for aid, task in self._finishing_drivers.items() if not task.done()
        }
        entry_shared = False
        environments: list[tuple[int, Any]] = []
        seen: set[int] = set()
        for aid in aids:
            session = self._sessions.get(aid)
            candidates = [self._startup_envs.get(aid)]
            if session is not None:
                candidates.extend(
                    [
                        getattr(session, "env", None),
                        getattr(getattr(session, "tool_execution", None), "environment", None),
                    ]
                )
            for environment in candidates:
                if environment is None:
                    continue
                if (
                    id(environment) in finishing_environments
                    and aid not in self._startup_tasks
                    and getattr(session, "_checkpointing_turn", False)
                    and not session.pending_execution_tasks
                ):
                    # This sibling is only saving a snapshot of the shared workspace.
                    continue
                if aid != 0 and environment is entry_environment:
                    entry_shared = True
                if id(environment) not in seen:
                    seen.add(id(environment))
                    environments.append((aid, environment))

        succeeded = True
        abort_tasks: set[asyncio.Task[Any]] = set()
        for aid, environment in environments:
            entry = environment is entry_environment
            finishing = id(environment) in finishing_environments
            if entry and not entry_shared and self._entry_patch_capturing:
                # The cancelled agent's tools have settled. The checkout now runs the diff reader.
                continue
            if finishing and isinstance(environment, RecoverableChangesPort):
                try:
                    environment.retain_changes()
                except Exception as exc:
                    succeeded = False
                    logger.error("session environment retention failed for aid %s: %s", aid, exc)
            try:
                revoke = getattr(environment, "revoke", None)
                if callable(revoke):
                    revoke()
            except BaseException as exc:
                succeeded = False
                logger.error("session environment revoke failed for aid %s: %s", aid, exc)
            # An interrupted entry still needs its checkout to publish or retain changes.
            abort = getattr(environment, "abort_execution" if entry else "abort", None)
            if finishing and not entry:
                abort = getattr(environment, "abort_execution", abort)
            if not callable(abort):
                continue
            try:
                result = abort()
                if inspect.isawaitable(result):
                    abort_tasks.add(asyncio.ensure_future(result))
            except BaseException as exc:
                succeeded = False
                logger.error("session environment abort failed for aid %s: %s", aid, exc)
        return succeeded, abort_tasks

    @staticmethod
    async def _finish_environment_aborts(
        abort_tasks: set[asyncio.Task[Any]], succeeded: bool, *, timeout: float | None,
    ) -> bool:
        if abort_tasks:
            done, pending = await asyncio.wait(abort_tasks, timeout=timeout)
            for task in done:
                try:
                    task.result()
                except BaseException as exc:
                    succeeded = False
                    logger.error("session environment abort task failed: %s", exc)
            for task in pending:
                task.cancel()
                task.add_done_callback(consume_task_result)
            if pending:
                succeeded = False
                logger.error("%s session environment abort task(s) missed the cleanup deadline", len(pending))
        return succeeded

    async def _release_worktree_pool_bounded(self, *, timeout: float) -> bool:
        async def release_pool() -> None:
            result = self._worktree_pool.release()
            if inspect.isawaitable(result):
                await result

        task = self._worktree_release_task
        if task is None or (task.done() and (task.cancelled() or task.exception() is not None)):
            task = asyncio.create_task(release_pool())
            self._worktree_release_task = task
        try:
            done, pending = await asyncio.wait({task}, timeout=timeout)
            if pending:
                task.cancel()
                task.add_done_callback(consume_task_result)
                return False
            task.result()
            return bool(done)
        except BaseException as exc:
            logger.error("worktree pool release failed: %s", exc)
            return False
