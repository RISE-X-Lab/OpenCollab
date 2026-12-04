"""Workflow cleanup, final persistence, and trace diagnostics."""

from __future__ import annotations

import asyncio
import logging
import math
import os
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass
from typing import Any, Literal, TypeVar

from opencollab.adapters.env import LocalEnvironment
from opencollab.application.async_timeout import consume_task_result
from opencollab.application.exception_notes import add_exception_note
from opencollab.application.ports import TracePort
from opencollab.application.session_lifecycle import close_session_resources
from opencollab.application.workflow import WorkflowContext
from opencollab.bootstrap._workflow_runtime_manifest import (
    _workflow_manifest_payload,
    _write_workflow_manifest,
    _write_workflow_timeout_manifest,
)
from opencollab.bootstrap.agent_runtime import revoke_and_abort_environment, run_environment_hook
from opencollab.bootstrap.session_factory import WORKFLOW_MANIFEST_FILENAME

T = TypeVar("T")
logger = logging.getLogger(__name__)

@dataclass(frozen=True, slots=True)
class _WorkflowCleanupResult:
    succeeded: bool
    lingering: tuple[asyncio.Future[Any], ...] = ()
    failure: BaseException | None = None
    startup_deferred: bool = False

def _add_failure_note(error: BaseException, note: str) -> None:
    add_exception_note(error, note)

def _merge_failure(
    primary: BaseException | None,
    secondary: BaseException | None,
    *,
    note_prefix: str,
) -> BaseException | None:
    if primary is None:
        return secondary
    if secondary is not None:
        _add_failure_note(primary, f"{note_prefix}: {type(secondary).__name__}: {secondary}")
    return primary

def _close_tracer_capture(tracer: TracePort | None) -> BaseException | None:
    close = getattr(tracer, "close", None)
    if not callable(close):
        return None
    try:
        close()
    except BaseException as exc:
        return exc
    return None

def _inspect_tracer(tracer: TracePort | None) -> tuple[str | None, int, BaseException | None]:
    if tracer is None:
        return None, 0, None
    try:
        raw_error = getattr(tracer, "write_error", None)
        write_error = str(raw_error) if raw_error else None
        dropped_steps = int(getattr(tracer, "dropped_steps", 0) or 0)
        if dropped_steps < 0:
            raise ValueError("dropped_steps must be non-negative")
    except BaseException as exc:
        return None, 0, RuntimeError(
            f"workflow tracer diagnostics could not be inspected: {type(exc).__name__}: {exc}"
        )
    return write_error, dropped_steps, None

def _sticky_tracer_failure(
    write_error: str | None, dropped_steps: int, *, error_number: int | None = None,
) -> BaseException | None:
    if not write_error:
        return None
    message = f"trajectory write failed after dropping {dropped_steps} step(s): {write_error}"
    if isinstance(error_number, int) and not isinstance(error_number, bool):
        return OSError(error_number, message)
    return OSError(message)

def _positive_cleanup_timeout(value: float) -> float:
    if isinstance(value, bool):
        raise ValueError("cleanup_timeout must be a finite positive number")
    try:
        timeout = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError("cleanup_timeout must be a finite positive number") from exc
    if not math.isfinite(timeout) or timeout <= 0:
        raise ValueError("cleanup_timeout must be a finite positive number")
    return timeout

async def _wait_for_context_cleanup(ctx: WorkflowContext, *, timeout: float) -> bool:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    saw_empty = False
    while True:
        # Candidate finalizers keep their own worktrees until the close phase.
        pending = set(ctx.pending_cleanup_tasks) - ctx._deferred_candidate_cleanups
        for session in _executing_candidate_sessions(ctx):
            pending.update(session.pending_execution_tasks)
        if pending:
            saw_empty = False
            remaining = deadline - loop.time()
            if remaining <= 0:
                return False
            _done, unfinished = await asyncio.wait(ctx._workflow_cleanup_waiters(pending), timeout=remaining)
            if unfinished:
                return False
        elif saw_empty:
            return True
        else:
            saw_empty = True
        await asyncio.sleep(0)

def _executing_candidate_sessions(ctx: WorkflowContext) -> Iterator[Any]:
    return (
        session for session in ctx.sessions
        if id(session) in ctx._candidate_owned_session_ids and getattr(session, "pending_execution_tasks", ())
    )

def _session_environments(sessions: Iterable[Any]) -> tuple[Any, ...]:
    environments: list[Any] = []
    seen: set[int] = set()
    for session in sessions:
        environment = getattr(session, "env", None)
        if environment is None:
            environment = getattr(getattr(session, "tool_execution", None), "environment", None)
        if environment is not None and id(environment) not in seen:
            seen.add(id(environment))
            environments.append(environment)
    return tuple(environments)

def _session_persistence_errors(ctx: WorkflowContext) -> Iterator[Exception]:
    for session in ctx.sessions:
        yield from getattr(session, "persistence_errors", ())

def _session_persistence_succeeded(ctx: WorkflowContext) -> bool:
    return next(_session_persistence_errors(ctx), None) is None

async def _abort_session_environments(ctx: WorkflowContext, *, timeout: float) -> bool:
    release_tasks = ctx._deferred_candidate_cleanups | ctx._task_slot_release_tasks
    for task in set(ctx.pending_cleanup_tasks) - release_tasks:
        task.cancel()
    owns_source = getattr(ctx, "_cleanup_environment", True)
    source = getattr(ctx._factory, "_env", None)
    if not owns_source and source is None:
        return True
    environments = _session_environments(_workflow_owned_sessions(ctx))
    if not owns_source or ctx._environment_acquisitions:
        # Borrowed sources and sources still used for checkout stay available.
        environments = tuple(environment for environment in environments if environment is not source)
    aborts = [revoke_and_abort_environment(environment, timeout) for environment in environments]
    scheduled = {id(environment) for environment in environments}
    for environment in _session_environments(_executing_candidate_sessions(ctx)):
        if environment is source or id(environment) in scheduled or getattr(environment, "revoked", False):
            continue
        if callable(getattr(environment, "abort_execution", None)):
            aborts.append(run_environment_hook(environment, "abort_execution", timeout))
        elif isinstance(environment, LocalEnvironment):
            # The candidate lease removes the worktree after its local execution has stopped.
            aborts.append(revoke_and_abort_environment(environment, timeout))
    results = await asyncio.gather(*aborts, return_exceptions=True)
    return all(result is True for result in results)

async def _quiesce_workflow_context(
    ctx: WorkflowContext,
    *,
    timeout: float,
) -> tuple[bool, bool]:
    if await _wait_for_context_cleanup(ctx, timeout=timeout):
        return True, _session_persistence_succeeded(ctx)
    abort_succeeded = await _abort_session_environments(ctx, timeout=timeout)
    quiesced = await _wait_for_context_cleanup(ctx, timeout=timeout)
    # An unfinished checkout can retain its owner while the run publishes incomplete evidence.
    can_defer_checkout = not quiesced and _only_checkout_pending(ctx)
    return quiesced, abort_succeeded and (quiesced or can_defer_checkout) and _session_persistence_succeeded(ctx)

def _only_checkout_pending(ctx: WorkflowContext) -> bool:
    acquiring = {task for task in ctx._environment_acquisitions if not task.done()}
    if not acquiring or ctx._active_call_tasks or ctx._active_collection_calls or ctx._candidate_session_close_failed:
        return False
    return not (
        any(not task.done() and task not in acquiring for task in ctx._active_session_tasks)
        or any(not task.done() for task in ctx._deferred_candidate_cleanups)
        or any(
            not task.done()
            for session in ctx.sessions
            for task in getattr(session, "pending_cleanup_tasks", ())
        )
    )

def _workflow_owned_sessions(ctx: WorkflowContext) -> Iterator[Any]:
    # Candidate sessions remain in the run's evidence after their owner closes them.
    return (session for session in ctx.sessions if id(session) not in ctx._candidate_owned_session_ids)

async def _close_workflow_sessions(ctx: WorkflowContext) -> tuple[bool, list[BaseException]]:
    errors: list[BaseException] = []
    closed = await close_session_resources(_workflow_owned_sessions(ctx), timeout=None, errors=errors)
    deferred = await asyncio.gather(*ctx._deferred_candidate_cleanups, return_exceptions=True)
    errors.extend(result for result in deferred if isinstance(result, BaseException))
    persistence_errors = list(_session_persistence_errors(ctx))
    if persistence_errors:
        errors = list({id(error): error for error in (*errors, *persistence_errors)}.values())
    return (
        closed and not ctx._candidate_session_close_failed
        and all(result is None for result in deferred) and not persistence_errors,
        errors,
    )

async def _quiesce_and_finalize_workflow_context(
    ctx: WorkflowContext,
    *,
    timeout: float,
) -> _WorkflowCleanupResult:
    quiesced, succeeded = await _quiesce_workflow_context(ctx, timeout=timeout)
    if not quiesced:
        return _WorkflowCleanupResult(False, (_defer_workspace_release(ctx),), startup_deferred=succeeded)
    enqueued = True
    for session in _workflow_owned_sessions(ctx):
        enqueue = getattr(session, "enqueue_auto_save", None)
        if not callable(enqueue):
            continue
        try:
            enqueue()
        except Exception:
            enqueued = False
    # Execution has already quiesced. A slow final save can finish without aborting its workspace.
    if not await _wait_for_context_cleanup(ctx, timeout=timeout):
        return _WorkflowCleanupResult(False, (_defer_workspace_release(ctx),))
    final_succeeded = _session_persistence_succeeded(ctx)

    # After the sessions are closed, never before: removing a worktree an agent
    # still holds would take the tree out from under a live tool call.
    close_owner = asyncio.create_task(_close_workflow_sessions(ctx))
    try:
        done, _ = await asyncio.wait({close_owner}, timeout=timeout)
    except BaseException:
        close_owner.add_done_callback(consume_task_result)
        raise
    if close_owner not in done or ctx.pending_cleanup_tasks:
        return _WorkflowCleanupResult(False, (_defer_workspace_release(ctx, close_owner=close_owner),))

    closed, close_errors = close_owner.result()
    try:
        workspaces_released, pending_workspaces = await _release_isolated_workspaces(ctx, timeout=timeout)
    except Exception as failure:
        for error in close_errors:
            _add_failure_note(failure, f"workflow session cleanup also failed: {type(error).__name__}: {error}")
        raise
    failure = None
    if close_errors:
        first = close_errors[0]
        failure = RuntimeError(f"workflow session cleanup failed: {type(first).__name__}: {first}")
        failure.__cause__ = first
        for error in close_errors[1:]:
            _add_failure_note(failure, f"another session cleanup failed: {type(error).__name__}: {error}")
    return _WorkflowCleanupResult(
        succeeded
        and enqueued
        and final_succeeded
        and closed
        and workspaces_released,
        pending_workspaces,
        failure,
    )

def _defer_workspace_release(
    ctx: WorkflowContext, *, close_owner: asyncio.Task[tuple[bool, list[BaseException]]] | None = None,
) -> asyncio.Task[None]:
    async def release_after_close() -> None:
        if close_owner is None:
            await ctx.wait_for_pending_cleanup()
            await _close_workflow_sessions(ctx)
        else:
            await close_owner
        await ctx.wait_for_pending_cleanup()
        await ctx.release_isolated_workspaces()

    owner = asyncio.create_task(release_after_close())
    owner.add_done_callback(consume_task_result)
    return owner

async def _release_isolated_workspaces(
    ctx: WorkflowContext, *, timeout: float,
) -> tuple[bool, tuple[asyncio.Future[Any], ...]]:
    owner = asyncio.create_task(ctx.release_isolated_workspaces())
    try:
        done, _ = await asyncio.wait({owner}, timeout=timeout)
    except BaseException:
        owner.add_done_callback(consume_task_result)
        raise
    if owner not in done:
        owner.add_done_callback(consume_task_result)
        return False, (owner,)
    owner.result()
    return True, ()

def _defer_owned_environment_cleanup(
    env: Any, pending: tuple[asyncio.Future[Any], ...], *, timeout: float,
) -> asyncio.Task[None] | None:
    if env is None or not pending:
        return None

    async def close_after_pending() -> None:
        await asyncio.wait(pending)
        if not await run_environment_hook(env, "cleanup", timeout):
            logger.warning("Deferred workflow environment cleanup failed")

    owner = asyncio.create_task(close_after_pending())
    owner.add_done_callback(consume_task_result)
    return owner

async def _await_owned_with_cancellation(
    task: asyncio.Task[T],
) -> tuple[T, asyncio.CancelledError | None]:
    cancellation: asyncio.CancelledError | None = None
    while True:
        try:
            return await asyncio.shield(task), cancellation
        except asyncio.CancelledError as exc:
            if task.done() and task.cancelled():
                raise
            cancellation = cancellation or exc

def _persist_workflow_manifest(
    save_dir: str,
    *,
    name: str,
    args: dict[str, Any],
    ctx: WorkflowContext,
    tracer: TracePort | None,
    tracer_failure: BaseException | None,
    tracer_write_error: str | None,
    tracer_dropped_steps: int,
    status: Literal["completed", "stopped", "failed"],
    reason: str | None,
    failure_type: str | None,
    evidence_complete: bool,
    run_id: str | None = None,
    check_deadline: Callable[[], bool] | None = None,
) -> Exception | None:
    try:
        manifest = _workflow_manifest_payload(
            run_id=run_id,
            name=name,
            args=args,
            ctx=ctx,
            tracer=tracer,
            tracer_failure=tracer_failure,
            tracer_write_error=tracer_write_error,
            tracer_dropped_steps=tracer_dropped_steps,
            status=status,
            reason=reason,
            failure_type=failure_type,
            evidence_complete=evidence_complete,
        )
        _write_workflow_manifest(
            save_dir,
            name=name,
            args=args,
            ctx=ctx,
            tracer=tracer,
            tracer_failure=tracer_failure,
            tracer_write_error=tracer_write_error,
            tracer_dropped_steps=tracer_dropped_steps,
            status=status,
            reason=reason,
            failure_type=failure_type,
            evidence_complete=evidence_complete,
            manifest=manifest,
        )
        if check_deadline is not None and check_deadline():
            _write_workflow_timeout_manifest(os.path.join(save_dir, WORKFLOW_MANIFEST_FILENAME), manifest)
    except Exception as exc:
        return exc
    return None
