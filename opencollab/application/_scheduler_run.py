"""Scheduler public turn and quiescence loop."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable

from opencollab.application._session_run_shared import (
    _FILTERED_OUTPUT_REASON,
    _TRUNCATED_OUTPUT_REASON,
    _last_assistant_answer,
)
from opencollab.application.async_timeout import consume_task_result
from opencollab.application.exception_notes import add_exception_note
from opencollab.application.scheduler_types import SchedulerStalledError, SchedulerTurnError
from opencollab.domain.pending import RowStatus
from opencollab.domain.session import SessionPhase, SessionState

logger = logging.getLogger(__name__)

def _turn_answer(state: SessionState, turn_start: int, *, completed_answer: str | None = None) -> str:
    if state.phase is SessionPhase.ERROR and completed_answer is not None:
        return completed_answer
    if state.phase is SessionPhase.STOPPED and (
        state.terminal_reason == _FILTERED_OUTPUT_REASON
        or (completed_answer and state.terminal_reason == _TRUNCATED_OUTPUT_REASON)
    ):
        reply_start = state.completed_turn_start_message_index
        if reply_start is None:
            return completed_answer or ""
        return _last_assistant_answer(state.messages, max(turn_start, reply_start)) or completed_answer or ""
    return _last_assistant_answer(state.messages, turn_start)

class SchedulerRunMixin:
    async def run(
        self,
        user_message: str,
        cancel_event: asyncio.Event | None = None,
    ) -> str:
        """Compatibility entry point for an external turn addressed to Lead."""
        return await self.run_turn(0, user_message, cancel_event=cancel_event)

    def accepted_public_turn_answer(self, aid: int) -> str | None:
        if aid not in self._completed_public_turn_answers:
            return None
        answer = self._completed_public_turn_answers[aid]
        state = self._sessions[aid].state
        if state.submitted_summary:
            return state.submitted_summary
        if state.phase is SessionPhase.DONE or (
            state.phase is SessionPhase.STOPPED
            and state.terminal_reason in {_FILTERED_OUTPUT_REASON, _TRUNCATED_OUTPUT_REASON}
        ):
            finished = _last_assistant_answer(
                state.messages, state.completed_turn_start_message_index, include_tool_call_text=False,
            )
            if finished:
                return finished
        return answer or None

    async def run_turn(
        self,
        aid: int,
        user_message: str,
        *,
        cancel_event: asyncio.Event | None = None,
        on_accepted: Callable[[], None] | None = None,
    ) -> str:
        """Send an external user turn to ``aid`` and wait for team quiescence.

        A session that suspends on deferred work (``AWAITING_EVENTS``) returns
        its task while its children run; a child's completion re-activates it
        with a fresh task. So "all tasks done" is no longer the end — the team
        is finished only when no task is running, no pending table is
        outstanding, and every session is terminal or idle (``_quiescent``).

        ``on_accepted`` runs synchronously after the new input is recorded.
        """
        if isinstance(aid, bool) or not isinstance(aid, int) or aid < 0:
            raise ValueError("Agent aid must be a non-negative integer.")
        if cancel_event is not None and not isinstance(cancel_event, asyncio.Event):
            raise TypeError("cancel_event must be an asyncio.Event or None.")
        current_task = asyncio.current_task()
        if current_task is not None:
            self._active_run_tasks[current_task] = aid
        owns_turn = False
        try:
            lock = self._run_locks.setdefault(aid, asyncio.Lock())
            async with lock:
                owns_turn = True
                if cancel_event is not None:
                    self._turn_cancel_events[aid] = cancel_event
                try:
                    return await self._run_turn_exclusive(aid, user_message, on_accepted=on_accepted)
                finally:
                    self._completed_public_turn_answers.pop(aid, None)
                    if self._turn_cancel_events.get(aid) is cancel_event:
                        self._turn_cancel_events.pop(aid, None)
        except asyncio.CancelledError as cancellation:
            # Acquiring the run lock gives this caller ownership of the team
            # turn. A cancelled waiter only withdraws its queued request.
            if owns_turn and not self._shutting_down:
                if current_task is not None:
                    if self._active_run_tasks.get(current_task) == aid:
                        self._active_run_tasks.pop(current_task, None)
                try:
                    await self.cleanup()
                except Exception as exc:
                    add_exception_note(cancellation, f"scheduler cleanup also failed: {type(exc).__name__}: {exc}")
            raise
        finally:
            if current_task is not None:
                if self._active_run_tasks.get(current_task) == aid:
                    self._active_run_tasks.pop(current_task, None)

    async def _run_turn_exclusive(
        self, aid: int, user_message: str, *, on_accepted: Callable[[], None] | None = None,
    ) -> str:
        """Drive one externally visible agent turn under its per-aid lock."""
        # A prebuilt team must be seated before the first model call, so the
        # roster an assigned topology names is the roster that ran. No-op unless
        # the scheduler was constructed with ``prebuild_team``, and idempotent.
        await self.ensure_team_prebuilt()
        session = self._sessions.get(aid)
        scb = self.table.get(aid)
        if session is None or scb is None:
            if aid == 0 and self._lead_session is None:
                raise RuntimeError(
                    "Scheduler has no lead session. Call create_init_process() first."
                )
            raise ValueError(f"Cannot run user turn: no agent with aid {aid}.")
        if self._shutting_down:
            raise RuntimeError("Cannot run scheduler: scheduler is shutting down.")

        task = self._tasks.get(aid)
        if task is not None and not task.done():
            raise RuntimeError(f"Cannot run user turn for aid {aid}: agent is still running.")

        delivery = self._message_delivery_tasks.get(aid)
        if delivery is not None and not delivery.done():
            raise RuntimeError(f"Cannot run user turn for aid {aid}: message delivery is in progress.")

        # A durable restore may reopen a prior turn with completed failure rows
        # for children that cannot survive process restart. Finish that turn
        # before appending a new user message, preserving tool-call ordering.
        if session.state.phase is SessionPhase.AWAITING_EVENTS:
            turn_start = session.state.active_turn_start_message_index
            if turn_start is None:
                turn_start = len(session.state.messages)
            task = self._tasks.get(aid)
            if task is None or task.done():
                self._reserve_turn_lease(aid)
                self._start_agent_task(aid, session)
            await self._wait_for_restored_turn(aid, turn_start)

        # A reopened IDLE session can still own a queued or interrupted turn.
        turn_start = None
        if getattr(session.state, "pending_external_user_turn", None) is not None:
            turn_start = len(session.state.messages)
        elif session.state.phase is SessionPhase.IDLE:
            turn_start = session.state.active_turn_start_message_index
        if turn_start is not None:
            self._reserve_turn_lease(aid)
            self._start_agent_task(aid, session)
            await self._wait_for_restored_turn(aid, turn_start)

        cancel_event = self._turn_cancel_events.get(aid)
        if aid in self._cancelled_turn_inbox_holds:
            if cancel_event is not None and cancel_event.is_set():
                await self._wait_for_restored_turn(aid, len(session.state.messages))
            self._set_cancelled_turn_inbox_hold(aid, held=False)

        # Restored teammate messages are scheduler-owned turns. Deliver and
        # finish them before accepting the new external user turn.
        if self._message_inbox.get(aid):
            turn_start = len(session.state.messages)
            await self._drain_message_inbox(aid)
            task = self._tasks.get(aid)
            if (
                self._message_inbox.get(aid)
                or (task is not None and not task.done())
                or session.state.phase is SessionPhase.AWAITING_EVENTS
            ):
                await self._wait_for_restored_turn(aid, turn_start)

        if self._shutting_down:
            raise RuntimeError("Cannot run scheduler: scheduler is shutting down.")
        turn_start = len(session.state.messages)
        prior_lease = self._current_turn_lease(aid)
        if self._entry_agent_takes_the_pool(aid):
            self._reserve_turn_lease(aid)
        elif not self._reserve_message_budget(aid):
            raise RuntimeError(
                f"Cannot run user turn for aid {aid}: no token budget is available."
            )
        await self._append_user_turn_txn(aid, session, user_message, prior_lease)
        if on_accepted is not None and not self._shutting_down:
            try:
                on_accepted()
            except Exception:
                logger.exception("external turn admission callback failed for aid %s", aid)
        if self._shutting_down:
            self._release_turn_lease(aid)
            raise RuntimeError("Cannot run scheduler: scheduler is shutting down.")
        self._completed_public_turn_answers[aid] = None
        self._start_agent_task(aid, session)

        cancel_event = self._turn_cancel_events.get(aid)
        cancel_waiter = (
            asyncio.create_task(cancel_event.wait())
            if cancel_event is not None
            else None
        )
        cancellation_requested = bool(
            cancel_event is not None and cancel_event.is_set()
        )
        try:
            while True:
                for done_aid in [a for a, t in self._tasks.items() if t.done()]:
                    task = self._tasks.pop(done_aid, None)
                    if task is None:
                        continue
                    try:
                        task.result()
                    except asyncio.CancelledError:
                        logger.debug(
                            "background task for aid %s was cancelled",
                            done_aid,
                        )
                    except Exception as exc:
                        logger.error(
                            "background task for aid %s failed: %s",
                            done_aid,
                            exc,
                        )
                if cancel_waiter is not None and cancel_waiter.done():
                    cancellation_requested = True
                    cancel_waiter = None
                if cancellation_requested:
                    await self._settle_cancelled_suspended_turn(aid)
                pending = self._active_scheduler_tasks()
                if not pending:
                    # A terminal driver can exit before delivering its notice.
                    if any(self._unanswered.values()) and self._quiescent():
                        await self._drain_ready_message_inboxes()
                    if self._quiescent():
                        break
                    await self._wait_for_scheduler_progress(aid)
                    continue
                await self._wait_for_active_scheduler_tasks(pending, cancel_waiter)
        finally:
            if cancel_waiter is not None:
                cancel_waiter.cancel()
                await asyncio.gather(cancel_waiter, return_exceptions=True)

        self._write_manifest()

        # Limit the answer lookup to messages appended during this invocation.
        # This keeps the public return value free of the worktree diff stored on
        # the SCB and prevents a precheck-only turn from leaking an old answer.
        phase = scb.state.phase
        partial_answer = _turn_answer(
            scb.state, turn_start, completed_answer=self._completed_public_turn_answers[aid],
        )
        if phase in {SessionPhase.ERROR, SessionPhase.STOPPED}:
            raise SchedulerTurnError(
                aid,
                phase,
                scb.state.terminal_reason,
                partial_answer or None,
            )
        return partial_answer

    async def _wait_for_restored_turn(self, aid: int, turn_start: int) -> None:
        """Settle owned recovery work, observing the public turn's cancellation."""
        cancel_event = self._turn_cancel_events.get(aid)
        cancel_waiter = (
            asyncio.create_task(cancel_event.wait())
            if cancel_event is not None
            else None
        )
        cancellation_requested = bool(cancel_event is not None and cancel_event.is_set())
        scb = self.table.get(aid)
        try:
            while True:
                if cancel_event is not None and cancel_event.is_set():
                    cancellation_requested = True
                if cancel_waiter is not None and cancel_waiter.done():
                    cancel_waiter = None
                if cancellation_requested:
                    await self._settle_cancelled_suspended_turn(aid)
                task = self._tasks.get(aid)
                if scb.state.phase.is_terminal() and (task is None or task.done()):
                    break
                pending = self._active_scheduler_tasks()
                if not pending:
                    await self._wait_for_scheduler_progress(aid)
                    continue
                await self._wait_for_active_scheduler_tasks(pending, cancel_waiter)
        except asyncio.CancelledError:
            # The public caller performs bounded team cleanup after propagating
            # cancellation. A suspended recovery driver has already returned,
            # so record its owned target before cleanup inspects running tasks.
            self._finalize_cleanup_failure(aid)
            raise
        finally:
            if cancel_waiter is not None:
                cancel_waiter.cancel()
                await asyncio.gather(cancel_waiter, return_exceptions=True)

        # Cancellation may race with a successful recovery completion. The
        # caller still owns recovery, so finish it without accepting a new turn.
        if cancellation_requested and scb.state.phase is SessionPhase.DONE:
            scb.state.cancel("interrupted by user")
            self._autosave_session(aid)
        if cancellation_requested:
            partial_answer = _turn_answer(scb.state, turn_start) or None
            raise SchedulerTurnError(aid, scb.state.phase, scb.state.terminal_reason, partial_answer)

    def _turn_descendant_aids(self, aid: int) -> set[int]:
        """Return descendants referenced by this turn's live pending graph."""
        descendants: set[int] = set()
        changed = True
        while changed:
            changed = False
            parents = {aid, *descendants}
            for parent_aid in parents:
                parent = self.table.get(parent_aid)
                if parent is None:
                    continue
                for row in parent.state.pending_events.rows.values():
                    child_aid = row.ref
                    if (
                        row.status is RowStatus.PENDING
                        and isinstance(child_aid, int)
                        and not isinstance(child_aid, bool)
                        and child_aid != aid
                        and child_aid not in descendants
                    ):
                        descendants.add(child_aid)
                        changed = True
            for child_aid, origin in self._spawn_origin.items():
                if child_aid not in descendants and origin[0] in parents:
                    descendants.add(child_aid)
                    changed = True
            for child_aid, origin in self._startup_origin.items():
                if child_aid not in descendants and origin[0] in parents:
                    descendants.add(child_aid)
                    changed = True
        return descendants

    async def _settle_cancelled_suspended_turn(self, aid: int) -> None:
        """Cancel one suspended turn subtree without shutting down the team."""
        target = self.table.get(aid)
        if target is None or target.state.phase is not SessionPhase.AWAITING_EVENTS:
            return

        reason = "interrupted by user"
        failure = f"Error: {reason}"
        self._set_cancelled_turn_inbox_hold(aid, held=True)
        descendants = self._turn_descendant_aids(aid)
        # Close every wake gate in the subtree before cancelling any producer.
        # A leaf cancellation is delivered to its immediate parent first; if
        # only the public target were terminal, that delivery could resume an
        # intermediate suspended parent and create an untracked replacement
        # task while this finalizer awaited the original owners.
        for child_aid in descendants:
            self._set_cancelled_turn_inbox_hold(child_aid, held=True)
            child = self.table.get(child_aid)
            if child is not None and not child.state.phase.is_terminal():
                child.state.cancel("parent turn interrupted by user")
                if not child.result:
                    child.result = failure
        target.state.cancel(reason)
        target.result = failure

        owned_tasks = {
            task
            for child_aid in descendants
            for task in (
                self._tasks.get(child_aid),
                self._startup_tasks.get(child_aid),
            )
            if task is not None and not task.done()
        }
        for task in owned_tasks:
            task.cancel()
        if owned_tasks:
            try:
                done, _ = await asyncio.wait(owned_tasks)
            except asyncio.CancelledError as cancellation:
                # The CLI can exit while children are still unwinding. Record
                # the stopped turn before bounded scheduler cleanup takes over.
                try:
                    self._record_cancelled_turn_subtree(aid, descendants, reason)
                except Exception as exc:
                    add_exception_note(
                        cancellation, f"interrupted turn settlement also failed: {type(exc).__name__}: {exc}",
                    )
                raise
            for task in done:
                consume_task_result(task)
        self._record_cancelled_turn_subtree(aid, descendants, reason)

        await self.notify_unanswered_senders(aid, reason)
        await self._safe_emit_scheduler_event(
            self._events.agent_cancelled(aid, target.agent.name)
        )
        self._write_manifest()

    def _record_cancelled_turn_subtree(self, aid: int, descendants: set[int], reason: str) -> None:
        failure = f"Error: {reason}"
        for child_aid in (*descendants, aid):
            scb = self.table.get(child_aid)
            if scb is None:
                continue
            table = scb.state.pending_events
            for tool_call_id, row in tuple(table.rows.items()):
                if row.status is RowStatus.PENDING:
                    table.fill(
                        tool_call_id,
                        result=failure,
                        status=RowStatus.FAILED,
                        error=failure,
                    )
            for message in table.ordered_results():
                scb.state.append_message(message)
            if not table.is_empty() and scb.state.submitted_summary is not None:
                scb.state.append_message({"role": "assistant", "content": scb.state.submitted_summary})
            table.clear()
            scb.state.consume_queued_external_user_turn()
            scb.state.clear_active_turn()
            if not scb.state.phase.is_terminal():
                scb.state.cancel(
                    reason
                    if child_aid == aid
                    else "parent turn interrupted by user"
                )
            if child_aid == aid:
                scb.state.terminal_reason = reason
                scb.result = failure
            elif not scb.result:
                scb.result = failure
            self._spawn_origin.pop(child_aid, None)
            self._startup_origin.pop(child_aid, None)
            self._delivery_committed.discard(child_aid)
            self._release_leases(child_aid)
            self._turn_started_at.pop(child_aid, None)
            self._autosave_session(child_aid)

    def _message_budget_cleanup_tasks(self) -> set[asyncio.Task]:
        if not any(
            inbox and aid not in self._cancelled_turn_inbox_holds
            for aid, inbox in self._message_inbox.items()
        ):
            return set()
        # Any member's deferred grant can hold the shared budget an inbox needs.
        return {
            task
            for _aid, _grant, _baseline, tasks, finished in self._pending_provider_budget_leases.values()
            for task in tasks - finished
        }

    def _active_scheduler_tasks(self) -> set[asyncio.Task]:
        """Return live scheduler-owned producers, excluding the current waiter."""
        current = asyncio.current_task()
        # An accepted inbox can advance once its previous provider owner settles.
        # Waiting on that owner preserves its cancellation and usage accounting.
        message_cleanup = (
            task
            for aid, inbox in self._message_inbox.items()
            if inbox and aid not in self._cancelled_turn_inbox_holds
            for task in getattr(
                getattr(self._sessions.get(aid), "runner", None), "pending_cleanup_tasks", ()
            )
        )
        return {
            task
            for task in (
                *self._tasks.values(),
                *self._startup_tasks.values(),
                *self._message_delivery_tasks.values(),
                *message_cleanup,
                *self._message_budget_cleanup_tasks(),
            )
            if not task.done() and task is not current
        }

    async def _wait_for_active_scheduler_tasks(
        self, pending: set[asyncio.Task], cancel_waiter: asyncio.Task | None = None,
    ) -> None:
        budget_owners = self._message_budget_cleanup_tasks()
        budget_owners.discard(asyncio.current_task())
        waiting = pending | budget_owners
        if cancel_waiter is not None:
            waiting.add(cancel_waiter)
        done, _ = await asyncio.wait(waiting, return_when=asyncio.FIRST_COMPLETED)
        if done & budget_owners:
            await self._drain_ready_message_inboxes()

    async def _wait_for_scheduler_progress(self, aid: int) -> None:
        """Block for a producer completion or report a state with no producer."""
        settled_budget_owners: set[asyncio.Task] = set()
        while True:
            budget_owners = self._message_budget_cleanup_tasks()
            await self._drain_ready_message_inboxes()
            scb = self.table.get(aid)
            if scb is not None and scb.state.phase.is_terminal() and self._quiescent():
                return
            producers = self._active_scheduler_tasks()
            if producers:
                await self._wait_for_active_scheduler_tasks(producers)
                return
            budget_owners.update(self._message_budget_cleanup_tasks())
            callbacks = budget_owners - settled_budget_owners
            if not callbacks:
                raise SchedulerStalledError(aid)
            # A done task can still hold its grant until the registered usage
            # and reservation callbacks run. Follow them with an owned callback.
            callback_tail = asyncio.get_running_loop().create_future()
            remaining = set(callbacks)

            def after_budget_callback(task: asyncio.Task) -> None:
                remaining.discard(task)
                if not remaining and not callback_tail.done():
                    callback_tail.set_result(None)

            for task in callbacks:
                task.add_done_callback(after_budget_callback)
            await callback_tail
            settled_budget_owners.update(callbacks)

    def _quiescent(self) -> bool:
        """True when no session is mid-flight: none is awaiting events, none has
        an outstanding pending table, and every phase is terminal or idle.
        """
        if any(
            not task.done()
            for task in (
                *self._tasks.values(),
                *self._startup_tasks.values(),
                *self._message_delivery_tasks.values(),
            )
        ):
            return False
        for scb in self.table.entries.values():
            if (
                self._message_inbox.get(scb.aid)
                and scb.aid not in self._cancelled_turn_inbox_holds
            ):
                return False
            if not scb.state.pending_events.is_empty():
                return False
            if not (scb.state.phase.is_terminal() or scb.state.phase is SessionPhase.IDLE):
                return False
        return True
