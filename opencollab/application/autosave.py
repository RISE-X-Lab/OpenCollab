"""Persist session snapshots after lifecycle events."""

from __future__ import annotations

import asyncio
import logging
from contextvars import copy_context
from typing import Callable

from opencollab.application.ports import EventPublisherPort
from opencollab.domain.events import SessionRuntimeEvent as SessionEvent

# A returned diagnostic belongs to an already durable save. A raised error
# means the save has not been confirmed.
SaveOperation = Callable[[], Exception | None]
PrepareSave = Callable[[], SaveOperation | None]

SAVE_TRIGGERS = frozenset(
    {"user_message_appended", "step_end", "budget_reserve_allocated"}
)

logger = logging.getLogger(__name__)

def _run_save(operation: SaveOperation) -> tuple[bool, Exception | None]:
    try:
        diagnostic = operation()
    except BaseException as exc:
        if isinstance(exc, Exception):
            return False, exc
        error = RuntimeError(f"auto-save raised {type(exc).__name__}: {exc}")
        error.__cause__ = exc
        return False, error
    return True, diagnostic if isinstance(diagnostic, Exception) else None

class AutoSaveSubscriber(EventPublisherPort):
    """Persist consistent snapshots through one owned background worker.

    ``prepare_fn`` freezes mutable state on the event loop, then the worker
    runs file I/O in the default executor. Production saves append journal
    records and periodically compact them into an atomic base snapshot.
    Pending generations coalesce to the latest state while a write is active.

    The subscriber owns queued saves through caller cancellation. Callers must
    use a single subscriber per target to preserve write ordering.
    """

    def __init__(
        self,
        save_fn: SaveOperation,
        *,
        prepare_fn: PrepareSave | None = None,
    ):
        self._save = save_fn
        self._prepare = prepare_fn
        self._tail: asyncio.Task[None] | None = None
        self._owners: set[asyncio.Task[None]] = set()
        self._last_error: Exception | None = None
        self._failure_count = 0
        self._pending = False
        self._pending_admission: asyncio.Future[None] | None = None
        self._pending_results: list[asyncio.Future[bool | Exception]] = []
        self._step_end_save: tuple[SessionEvent, asyncio.Future[bool | Exception]] | None = None

    @property
    def last_error(self) -> Exception | None:
        """Most recent save error, retained after later successful saves."""
        return self._last_error

    @property
    def failure_count(self) -> int:
        return self._failure_count

    @property
    def pending_tasks(self) -> tuple[asyncio.Task[None], ...]:
        """Queued or active saves that teardown must await."""
        return tuple(owner for owner in self._owners if not owner.done())

    async def emit(self, event: SessionEvent) -> None:
        if event.type not in SAVE_TRIGGERS:
            return
        if event.type == "step_end":
            _, result = self.enqueue_with_result()
            self._step_end_save = event, result
        else:
            self._enqueue()
        # Let the owned worker freeze the first pending generation before the
        # caller continues mutating session state, without waiting for I/O.
        await asyncio.sleep(0)

    async def wait_for_step_save(self, event: SessionEvent) -> bool | Exception:
        step = self._step_end_save
        if step is not None and step[0] is event:
            result = step[1]
        else:
            _, result = self.enqueue_with_result()
        return await asyncio.shield(result)

    def enqueue(self, *, after: asyncio.Future[None] | None = None) -> asyncio.Task[None]:
        """Queue a save, optionally waiting for writer admission before capture."""
        return self._enqueue(after=after)

    def enqueue_with_result(self) -> tuple[asyncio.Task[None], asyncio.Future[bool | Exception]]:
        """Report whether this or a newer coalesced snapshot was saved."""
        result: asyncio.Future[bool | Exception] = asyncio.get_running_loop().create_future()
        return self._enqueue(result), result

    def _enqueue(
        self,
        result: asyncio.Future[bool | Exception] | None = None,
        *,
        after: asyncio.Future[None] | None = None,
    ) -> asyncio.Task[None]:
        """Queue one generation, coalescing it behind an active write."""
        loop = asyncio.get_running_loop()
        self._pending = True
        owner = self._tail
        if owner is not None and owner.get_loop() is not loop:
            if not owner.done():
                error = RuntimeError("auto-save subscriber cannot span active event loops")
                self._record_failure(error)
                raise error
            owner = None
        if result is not None:
            self._pending_results.append(result)
        if after is not None:
            self._pending_admission = after
        if owner is not None and not owner.done():
            return owner
        owner = loop.create_task(self._drain_latest())
        self._tail = owner
        self._owners.add(owner)
        owner.add_done_callback(self._save_done)
        return owner

    async def _drain_latest(self) -> None:
        cancelled = False
        waiting: list[asyncio.Future[bool | Exception]] = []
        latest_failure: Exception | None = None
        while self._pending:
            self._pending = False
            waiting.extend(self._pending_results)
            self._pending_results.clear()
            admission, self._pending_admission = self._pending_admission, None
            try:
                if admission is not None:
                    cancelled = await self._wait_owned(admission) or cancelled
                    if admission.cancelled():
                        raise RuntimeError("auto-save writer admission was cancelled")
                    admission.result()
                operation = self._save if self._prepare is None else self._prepare()
            except Exception as exc:
                saved = False
                error = exc
            else:
                if operation is None:
                    continue
                # Submit before a short-lived loop can cancel its remaining tasks.
                loop = asyncio.get_running_loop()
                write = loop.run_in_executor(None, copy_context().run, _run_save, operation)
                cancelled = await self._wait_owned(write) or cancelled
                saved, error = write.result()
            if error is not None:
                self._record_failure(error)
                if not saved:
                    if waiting:
                        latest_failure = error
                    continue
            for result in waiting:
                if not result.done():
                    result.set_result(True)
            waiting.clear()
            latest_failure = None
        for result in waiting:
            if not result.done():
                result.set_result(latest_failure if latest_failure is not None else False)
        if cancelled:
            raise asyncio.CancelledError

    @staticmethod
    async def _wait_owned(owner: asyncio.Future[object]) -> bool:
        """Finish one submitted save while preserving caller cancellation."""
        cancelled = False
        while not owner.done():
            try:
                await asyncio.shield(owner)
            except asyncio.CancelledError:
                if owner.done():
                    break
                cancelled = True
            except BaseException:
                break
        return cancelled

    def _record_failure(self, exc: Exception) -> None:
        self._last_error = exc
        self._failure_count += 1
        logger.warning("auto-save failed: %s", exc)

    def _save_done(self, owner: asyncio.Task[None]) -> None:
        self._owners.discard(owner)
        if self._tail is owner:
            self._tail = None
        if not owner.cancelled():
            owner.exception()
