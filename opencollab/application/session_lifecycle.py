"""Bounded teardown for resources owned by completed sessions."""

from __future__ import annotations

import asyncio
import inspect
from collections.abc import Iterable
from typing import Any

from opencollab.application.async_timeout import (
    cancel_tasks_and_wait,
    consume_task_result,
)


def _completed_session_output_before(session: Any, deadline: float | None) -> str | None:
    completed = getattr(getattr(session, "runner", None), "_completed_turn_output", None)
    if deadline is None or completed is None:
        return None
    finished_at, output = completed
    return output if finished_at < deadline else None


def _budget_replay_output_before(session: Any, deadline: float | None) -> str | None:
    partial = getattr(getattr(session, "runner", None), "_budget_replay_partial", None)
    if deadline is None or partial is None:
        return None
    finished_at, output = partial
    return output if finished_at < deadline else None


def _settled_session_output_before(session: Any, deadline: float | None) -> str | None:
    output = _completed_session_output_before(session, deadline)
    return _budget_replay_output_before(session, deadline) if output is None else output


async def close_session_resources(
    sessions: Iterable[Any],
    *,
    timeout: float | None,
    errors: list[BaseException] | None = None,
) -> bool:
    """Close each unique session and report whether every close succeeded."""
    close_tasks: set[asyncio.Task[Any]] = set()
    failures: list[BaseException] = []
    seen: set[int] = set()
    for session in sessions:
        if id(session) in seen:
            continue
        seen.add(id(session))
        close = getattr(session, "aclose", None)
        if not callable(close):
            continue
        try:
            outcome = close()
        except BaseException as exc:
            failures.append(exc)
            continue
        if inspect.isawaitable(outcome):
            close_tasks.add(asyncio.ensure_future(outcome))

    pending: set[asyncio.Task[Any]] = set()
    if close_tasks:
        _done, pending = await asyncio.wait(close_tasks, timeout=timeout)
    if pending and timeout is not None:
        pending = await cancel_tasks_and_wait(pending, timeout=timeout)
    for task in close_tasks - pending:
        try:
            task.result()
        except BaseException as exc:
            failures.append(exc)
    for task in pending:
        task.add_done_callback(consume_task_result)
    if errors is not None:
        errors.extend(failures)
    return not failures and not pending

__all__ = ["close_session_resources"]
