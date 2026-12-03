"""Timeout and cleanup runtime primitives for :class:`WorkflowContext`.

The workflow engine keeps orchestration policy in ``workflow.py`` while this
small mixin owns the process-local lifecycle of calls, leases, semaphore
permits, and deadline-bound tasks.  Keeping those mechanics together makes
the cancellation contract auditable without changing the public context API.

Pure application layer: domain + stdlib imports only.
"""

from __future__ import annotations

import asyncio
import math
import time
from collections.abc import Awaitable, Callable, Iterable, Iterator
from contextlib import contextmanager
from typing import Any

from opencollab.application.async_timeout import (
    CallerTimeoutError,
    await_owned_operation,
    consume_task_result,
)
from opencollab.application.workflow_budget import _ConcurrencyPermit

DEFAULT_INTERNAL_COMMIT_TIMEOUT_SECONDS = 120.0

class WorkflowRuntimeMixin:
    """Call cleanup, concurrency permits, and timeout helpers."""

    async def _run_workflow_body(
        self, workflow_fn: Callable[[Any, dict[str, Any]], Awaitable[Any]], args: dict[str, Any],
    ) -> Any:
        self._workflow_body_task = asyncio.current_task()
        try:
            return await workflow_fn(self, args)
        finally:
            self._workflow_body_task = None

    @contextmanager
    def _own_workflow_call(self, *, collection: bool = False) -> Iterator[None]:
        owner = self._begin_workflow_call(asyncio.current_task(), collection=collection)
        try:
            yield
        finally:
            self._finish_workflow_call(owner, collection=collection)

    def _begin_workflow_call(
        self, task: asyncio.Task[Any] | None, *, collection: bool = False,
    ) -> asyncio.Task[Any] | None:
        calls = self._active_collection_calls if collection else self._active_call_tasks
        if task is None or task in calls:
            return None
        calls[task] = asyncio.get_running_loop().create_future()
        return task

    def _finish_workflow_call(self, owner: asyncio.Task[Any] | None, *, collection: bool = False) -> None:
        if owner is not None:
            calls = self._active_collection_calls if collection else self._active_call_tasks
            calls.pop(owner).set_result(None)

    def _workflow_cleanup_waiters(
        self, tasks: Iterable[asyncio.Task[Any]],
    ) -> tuple[asyncio.Future[Any], ...]:
        # A caller task may keep running after its last workflow call returns.
        collections = self._active_collection_calls if self._active_collection_budget.get() is None else {}
        return tuple(
            self._active_call_tasks.get(task, collections.get(task, task)) for task in tasks
        )

    @staticmethod
    def _lease_cleanup_tasks(
        lease: Any,
        *,
        include_done: bool = False,
    ) -> set[asyncio.Task[Any]]:
        current = asyncio.current_task()
        tasks = set(lease.pending_tasks or [])
        for session in lease.sessions:
            tasks.update(getattr(session, "pending_cleanup_tasks", ()))
        return {
            task
            for task in tasks
            if task is not current and (include_done or not task.done())
        }

    async def _release_call_after_tasks(
        self,
        lease: Any,
        *,
        release_slot: bool,
    ) -> None:
        """Release one timed-out call's budget and slot after it is quiescent."""
        try:
            saw_empty = False
            while True:
                pending = self._lease_cleanup_tasks(lease)
                if pending:
                    saw_empty = False
                    await asyncio.gather(*pending, return_exceptions=True)
                elif saw_empty:
                    return
                else:
                    saw_empty = True
                # Completion callbacks may enqueue a late-usage checkpoint.
                await asyncio.sleep(0)
        finally:
            self.budget.release(lease)
            if release_slot:
                self._semaphore.release()

    def _release_lease_when_quiescent(
        self,
        lease: Any,
        *,
        release_slot: bool,
    ) -> bool:
        """Release now, or hand the lease and semaphore slot to cleanup."""
        pending = self._lease_cleanup_tasks(lease, include_done=True)
        if not pending:
            self.budget.release(lease)
            return False
        cleanup_task = asyncio.create_task(
            self._release_call_after_tasks(
                lease,
                release_slot=release_slot,
            )
        )
        self._track_pending_cleanup(cleanup_task)
        if not release_slot:
            permit = self._active_concurrency_permit.get()
            if permit is not None and permit.owner is asyncio.current_task():
                permit.pending_cleanup_tasks.append(cleanup_task)
        return release_slot

    async def _release_slot_after_tasks(
        self,
        tasks: list[asyncio.Task[Any]],
    ) -> None:
        try:
            await asyncio.gather(*tasks, return_exceptions=True)
        finally:
            self._semaphore.release()

    async def _run_with_concurrency_permit(
        self,
        operation: Callable[[], Awaitable[Any]],
        *,
        deadline: float | None = None,
    ) -> Any:
        """Run one collection unit under a task-reentrant shared permit."""
        current = asyncio.current_task()
        active = self._active_concurrency_permit.get()
        if active is not None and active.owner is current:
            await self._wait_for_admission(
                lambda: asyncio.gather(
                    *(asyncio.shield(task) for task in active.pending_cleanup_tasks if not task.done()),
                    return_exceptions=True,
                ),
                deadline,
            )
            return await operation()

        await self._wait_for_admission(self._semaphore.acquire, deadline, release=self._semaphore.release)
        permit = _ConcurrencyPermit(owner=current, pending_cleanup_tasks=[])
        token = self._active_concurrency_permit.set(permit)
        handed_to_cleanup = False
        try:
            return await operation()
        finally:
            pending = [
                task for task in permit.pending_cleanup_tasks if not task.done()
            ]
            if pending:
                release_task = asyncio.create_task(
                    self._release_slot_after_tasks(pending)
                )
                self._track_pending_cleanup(release_task)
                handed_to_cleanup = True
            self._active_concurrency_permit.reset(token)
            if not handed_to_cleanup:
                self._semaphore.release()

    async def _wait_for_admission(
        self,
        wait: Callable[[], Awaitable[Any]],
        deadline: float | None,
        *,
        release: Callable[[], None] | None = None,
    ) -> None:
        remaining = self._remaining_timeout(deadline)
        if remaining is None:
            await wait()
            return
        owner = asyncio.ensure_future(wait())

        async def undo_admission() -> None:
            owner.cancel()
            await asyncio.wait({owner})
            try:
                owner.result()
            except BaseException:
                return
            if release is not None:
                release()

        # A grant can arrive in the same event-loop turn as cancellation.
        try:
            done, _ = await asyncio.wait({owner}, timeout=remaining)
        except asyncio.CancelledError:
            await await_owned_operation(undo_admission())
            raise
        if not done or (deadline is not None and time.monotonic() >= deadline):
            await await_owned_operation(undo_admission(), propagate_cancellation=True)
            raise CallerTimeoutError
        owner.result()

    def _track_pending_cleanup(self, task: asyncio.Task[Any]) -> None:
        """Own a background cleanup task and always consume its final result."""
        if task.done():
            consume_task_result(task)
            return
        self._pending_cleanup_tasks.add(task)
        task.add_done_callback(self._pending_cleanup_done)

    def _pending_cleanup_done(self, task: asyncio.Task[Any]) -> None:
        self._pending_cleanup_tasks.discard(task)
        consume_task_result(task)

    def _active_session_done(self, task: asyncio.Task[Any]) -> None:
        self._active_session_tasks.discard(task)
        consume_task_result(task)

    @staticmethod
    def _normalize_timeout(timeout: float | None) -> float | None:
        if timeout is None:
            return None
        if isinstance(timeout, bool):
            raise ValueError("workflow timeout must be positive, finite, infinity, or None")
        try:
            timeout_seconds = float(timeout)
        except (TypeError, ValueError) as exc:
            raise ValueError(
                "workflow timeout must be positive, finite, infinity, or None"
            ) from exc
        if math.isnan(timeout_seconds) or timeout_seconds <= 0:
            raise ValueError(
                "workflow timeout must be positive, finite, infinity, or None"
            )
        if math.isinf(timeout_seconds):
            return None
        return timeout_seconds

    async def _run_with_timeout(self, awaitable: Awaitable[Any], timeout: float | None) -> Any:
        timeout_seconds = self._normalize_timeout(timeout)
        task = asyncio.ensure_future(awaitable)
        self._active_session_tasks.add(task)
        task.add_done_callback(self._active_session_done)
        try:
            if timeout_seconds is None:
                return await asyncio.shield(task)
            done, _pending = await asyncio.wait({task}, timeout=timeout_seconds)
            if task in done:
                return task.result()
            task.cancel()
            raise CallerTimeoutError
        except (CallerTimeoutError, asyncio.CancelledError):
            if not task.done():
                task.cancel()
            lease = self._active_budget_lease.get()
            if not task.done():
                self._track_pending_cleanup(task)
            if lease is not None and not task.done():
                if lease.pending_tasks is None:
                    lease.pending_tasks = []
                lease.pending_tasks.append(task)
            raise

    def _timeout_deadline(self, timeout: float | None) -> float | None:
        timeout_seconds = self._normalize_timeout(timeout)
        if timeout_seconds is None:
            return self._deadline_monotonic
        deadline = time.monotonic() + timeout_seconds
        return deadline if self._deadline_monotonic is None else min(deadline, self._deadline_monotonic)

    @staticmethod
    def _remaining_timeout(deadline: float | None) -> float | None:
        if deadline is None:
            return None
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise CallerTimeoutError
        return remaining
