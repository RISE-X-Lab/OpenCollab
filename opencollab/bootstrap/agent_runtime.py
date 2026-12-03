"""Owned lifecycle for one programmatic Agent execution."""

from __future__ import annotations

import asyncio
import inspect
import logging
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any, Literal

from opencollab.adapters.llm.retry import _with_native_retry_budget_scope
from opencollab.application.async_timeout import (
    await_owned_operation,
    cancel_tasks_and_wait,
    consume_task_result,
    force_task_terminal,
)
from opencollab.application.exception_notes import add_exception_note
from opencollab.application.ports import LLMPort, TracePort
from opencollab.application.run_control import RunControl
from opencollab.application.session_lifecycle import _completed_session_output_before, close_session_resources
from opencollab.bootstrap.container import build_workspace_safety_policy
from opencollab.bootstrap.session_factory import build_session
from opencollab.domain.agent import Agent

logger = logging.getLogger(__name__)


class AgentRuntimeLifecycleError(RuntimeError):
    """Agent-owned work could not reach a proven terminal state."""

@dataclass(slots=True)
class AgentRuntimeResult:
    output: str | None
    outcome: Literal["completed", "timed_out", "failed"]
    error: Exception | None
    phase: str
    terminal_reason: str | None
    tokens_spent: int
    step_count: int
    markup_recovered: int
    cleanup_quiesced: bool
    environment_cleanup_quiesced: bool | None
    environment_quiesced: bool | None
    persistence_errors: tuple[str, ...]
    observation_errors: tuple[str, ...] = ()

async def _run_session(session: Any, prompt: str) -> str:
    await session.add_user_message(prompt)
    return await session.run_loop()

async def _environment_hook_failure(environment: Any, name: str, timeout: float) -> BaseException | None:
    hook = getattr(environment, name, None)
    if not callable(hook):
        return RuntimeError(f"environment has no {name} hook")
    try:
        outcome = hook()
    except Exception as exc:
        return exc
    if not inspect.isawaitable(outcome):
        return None
    owner = asyncio.ensure_future(outcome)
    _done, pending = await asyncio.wait({owner}, timeout=timeout)
    if pending:
        terminal = await force_task_terminal(owner, timeout=timeout)
        if not terminal:
            owner.add_done_callback(consume_task_result)
        return asyncio.TimeoutError(f"environment {name} hook exceeded its cleanup deadline")
    try:
        owner.result()
    except BaseException as exc:
        return exc
    return None

async def run_environment_hook(environment: Any, name: str, timeout: float) -> bool:
    return await _environment_hook_failure(environment, name, timeout) is None

async def _environment_abort_failure(environment: Any, timeout: float) -> BaseException | None:
    revoke = getattr(environment, "revoke", None)
    revoke_failure: Exception | None = None
    if callable(revoke):
        try:
            revoke()
        except Exception as exc:
            revoke_failure = exc
    abort_failure = await _environment_hook_failure(environment, "abort", timeout)
    if revoke_failure is not None and abort_failure is not None:
        add_exception_note(
            abort_failure, f"environment revocation also failed: {type(revoke_failure).__name__}: {revoke_failure}",
        )
    return abort_failure or revoke_failure

async def revoke_and_abort_environment(environment: Any, timeout: float) -> bool:
    return await _environment_abort_failure(environment, timeout) is None

async def _wait_session_tasks(session: Any, timeout: float) -> bool:
    pending = {
        task
        for task in session.pending_cleanup_tasks
        if not task.done() and task is not asyncio.current_task()
    }
    if pending:
        _done, pending = await asyncio.wait(pending, timeout=timeout)
    return not pending and not session.pending_cleanup_tasks

async def _terminate_session_tasks(session: Any, timeout: float) -> bool:
    """Cancel overdue session owners and wait one bounded phase for quiescence."""
    pending = {
        task
        for task in session.pending_cleanup_tasks
        if not task.done() and task is not asyncio.current_task()
    }
    if pending:
        pending = await await_owned_operation(
            cancel_tasks_and_wait(pending, timeout=timeout),
            propagate_cancellation=True,
        )
    return not pending and not any(
        not task.done() for task in session.pending_cleanup_tasks
    )

async def _finalize_session(
    session: Any,
    *,
    timeout: float,
    cleanup_environment: Callable[[], Awaitable[bool]] | None,
    errors: list[BaseException],
) -> bool:
    quiesced = await _wait_session_tasks(session, timeout)
    if not quiesced and getattr(session, "_autosave_acquisition", None) is not None:
        return False
    persistence_ready = False
    try:
        save_owner = session.enqueue_auto_save()
    except Exception as exc:
        errors.append(exc)
    else:
        persistence_ready = session.auto_save_path is None or save_owner is not None
    persistence_quiesced = await _wait_session_tasks(session, timeout)
    cleanup_quiesced = cleanup_environment is None or await cleanup_environment()
    llm_quiesced = await close_session_resources((session,), timeout=timeout, errors=errors)
    if quiesced and persistence_quiesced and cleanup_quiesced and llm_quiesced:
        finish = getattr(session, "_finish_run_control", None)
        if finish is not None:
            finish()
        elif (runner := getattr(session, "runner", None)) is not None:
            runner.finish_run_control()
    return (
        quiesced
        and persistence_ready
        and persistence_quiesced
        and cleanup_quiesced
        and llm_quiesced
        and not session.persistence_errors
    )

def _result(
    session: Any,
    *,
    output: str | None,
    outcome: Literal["completed", "timed_out", "failed"],
    error: Exception | None,
    cleanup_quiesced: bool,
    cleanup_environment: bool,
) -> AgentRuntimeResult:
    return AgentRuntimeResult(
        output=output,
        outcome=outcome,
        error=error,
        phase=session.phase.value,
        terminal_reason=session.state.terminal_reason,
        tokens_spent=session.used_tokens,
        step_count=session.step_count,
        markup_recovered=int(getattr(session, "markup_recovered", 0)),
        cleanup_quiesced=cleanup_quiesced,
        environment_cleanup_quiesced=True if cleanup_environment else None,
        environment_quiesced=True if cleanup_environment else None,
        persistence_errors=tuple(str(error) for error in session.persistence_errors),
        observation_errors=getattr(getattr(session, "runner", None), "observation_errors", ()),
    )

def _note_environment_failure(error: BaseException, failure: BaseException | None) -> None:
    if failure is not None:
        detail = f"environment cleanup also failed: {type(failure).__name__}: {failure}"
        if failure.__cause__ is not None:
            detail += f" ({type(failure.__cause__).__name__}: {failure.__cause__})"
        add_exception_note(error, detail)

@_with_native_retry_budget_scope
async def run_agent(
    *,
    agent: Agent,
    environment: Any,
    prompt: str,
    max_tokens: int | None,
    max_steps: int | None,
    timeout_seconds: float | None,
    cleanup_timeout_seconds: float,
    transcript_path: str | None,
    tracer: TracePort | None = None,
    llm: LLMPort | None = None,
    llm_timeout_seconds: float = 600.0,
    cleanup_environment: bool = False,
    agent_profile: Any | None = None,
    run_id: str | None = None,
    run_control: RunControl | None = None,
    started_at: float | None = None,
) -> AgentRuntimeResult:
    """Run one Agent and return only after cleanup and final save quiesce."""
    if started_at is None:
        started_at = time.monotonic()
    deadline = None if timeout_seconds is None else started_at + timeout_seconds
    try:
        session = build_session(
            agent=agent,
            env=environment,
            tracer=tracer,
            max_budget_tokens=max_tokens,
            max_steps=max_steps,
            auto_save_path=transcript_path,
            safety_policy=build_workspace_safety_policy(environment),
            llm=llm,
            llm_timeout=llm_timeout_seconds,
            agent_profile=agent_profile,
            run_id=run_id,
            run_control=run_control,
            default_deadline_monotonic=deadline,
        )
    except BaseException as exc:
        if cleanup_environment:
            cleaned = await await_owned_operation(
                run_environment_hook(environment, "cleanup", cleanup_timeout_seconds),
                propagate_cancellation=False,
            )
            if not cleaned:
                add_exception_note(exc, "environment cleanup after session construction failure did not complete")
        raise
    if cleanup_environment and run_control is not None:
        session.runner._defer_run_control_cleanup(True)

    turn_finished_at: float | None = None

    async def run_owned_turn() -> str | None:
        nonlocal turn_finished_at
        if deadline is not None and time.monotonic() >= deadline:
            return None
        output = await _run_session(session, prompt)
        turn_finished_at = time.monotonic()
        return output

    owner = asyncio.create_task(run_owned_turn())
    finalization_task: asyncio.Task[bool] | None = None
    finalization_errors: list[BaseException] = []
    finalization_succeeded = False
    finalization_attempts = 0
    max_finalization_attempts = 2
    stop_task: asyncio.Task[tuple[BaseException | None, bool, bool]] | None = None
    deferred_close: asyncio.Task[None] | None = None
    environment_cleanup_failure: BaseException | None = None
    environment_cleaned = False

    async def cleanup_owned_environment() -> bool:
        nonlocal environment_cleanup_failure, environment_cleaned
        environment_cleanup_failure = await _environment_hook_failure(
            environment, "cleanup", cleanup_timeout_seconds,
        )
        environment_cleaned = environment_cleanup_failure is None
        return environment_cleaned

    def finish_environment_observation() -> None:
        if environment_cleaned and run_control is not None:
            session.runner._defer_run_control_cleanup(False)

    def lifecycle_failure(
        message: str,
        *,
        primary: BaseException | None = None,
        abort_failure: BaseException | None = None,
    ) -> AgentRuntimeLifecycleError:
        failure = AgentRuntimeLifecycleError(message)
        environment_error = environment_cleanup_failure or abort_failure
        diagnostics = {id(error): error for error in (*finalization_errors, *session.persistence_errors)}
        cause = primary or environment_error or next(iter(diagnostics.values()), None)
        failure.__cause__ = cause
        if primary is not None:
            _note_environment_failure(primary, environment_error)
        for error in diagnostics.values():
            if error is not cause and error is not environment_error:
                add_exception_note(
                    primary or failure, f"agent session cleanup also failed: {type(error).__name__}: {error}",
                )
        return failure

    def record_finalization_result(task: asyncio.Task[bool]) -> bool:
        nonlocal finalization_task, finalization_succeeded
        try:
            succeeded = task.result()
        except BaseException as exc:
            finalization_errors.append(exc)
            succeeded = False
        if succeeded:
            finalization_succeeded = True
        elif finalization_task is task:
            finalization_task = None
        return succeeded

    async def finalize_attempt() -> bool:
        nonlocal finalization_task, finalization_attempts
        if finalization_succeeded:
            return True
        if finalization_task is None:
            if finalization_attempts >= max_finalization_attempts:
                return False
            finalization_attempts += 1
            finalization_errors.clear()
            finalization_task = asyncio.create_task(
                _finalize_session(
                    session,
                    timeout=cleanup_timeout_seconds,
                    cleanup_environment=cleanup_owned_environment if cleanup_environment else None,
                    errors=finalization_errors,
                )
            )
        task = finalization_task
        try:
            await await_owned_operation(task, propagate_cancellation=True)
        except asyncio.CancelledError:
            if task.done():
                record_finalization_result(task)
            raise
        except BaseException:
            if task.done():
                record_finalization_result(task)
            return False
        return record_finalization_result(task)

    async def finalize_with_retry() -> bool:
        if deferred_close is not None:
            return False
        if finalization_succeeded:
            return True
        while not finalization_succeeded:
            if (
                finalization_task is None
                and finalization_attempts >= max_finalization_attempts
            ):
                break
            if await finalize_attempt():
                return True
            await _terminate_session_tasks(session, cleanup_timeout_seconds)
        await _terminate_session_tasks(session, cleanup_timeout_seconds)
        return False

    async def stop_owned() -> tuple[BaseException | None, bool, bool]:
        nonlocal deferred_close
        abort_failure = (
            await _environment_abort_failure(environment, cleanup_timeout_seconds)
            if cleanup_environment else None
        )
        terminal = await force_task_terminal(owner, timeout=cleanup_timeout_seconds)
        if not terminal and getattr(session, "_autosave_acquisition", None) is not None:
            async def finish_stopped_startup() -> None:
                await asyncio.wait({owner})
                while tasks := session.pending_cleanup_tasks:
                    await asyncio.wait(tasks)
                closed = await close_session_resources((session,), timeout=None)
                if closed and cleanup_environment:
                    closed = await cleanup_owned_environment()
                if closed and abort_failure is None:
                    finish_environment_observation()
                if not closed:
                    logger.warning("Agent cleanup after deferred autosave admission failed")

            owner.add_done_callback(consume_task_result)
            deferred_close = asyncio.create_task(finish_stopped_startup())
            deferred_close.add_done_callback(consume_task_result)
        finalized = await finalize_with_retry()
        if (
            terminal and finalized and isinstance(abort_failure, OSError)
            and not isinstance(abort_failure, (TimeoutError, asyncio.TimeoutError))
        ):
            # A failed unlink can be repaired by finalization. Confirm abort on the settled owner.
            abort_failure = await _environment_abort_failure(environment, cleanup_timeout_seconds)
        if abort_failure is None:
            finish_environment_observation()
        return abort_failure, terminal, finalized

    async def stop_once(*, propagate_cancellation: bool) -> tuple[BaseException | None, bool, bool]:
        nonlocal stop_task
        if stop_task is None:
            stop_task = asyncio.create_task(stop_owned())
        return await await_owned_operation(
            stop_task,
            propagate_cancellation=propagate_cancellation,
        )

    try:
        remaining = None if deadline is None else max(0.0, deadline - time.monotonic())
        _done, pending = await asyncio.wait({owner}, timeout=remaining)
        if pending:
            abort_failure, terminated, finalized = await stop_once(
                propagate_cancellation=True
            )
            if abort_failure is not None or not terminated or not finalized:
                raise lifecycle_failure(
                    "timed-out agent did not reach a quiescent terminal state",
                    abort_failure=abort_failure,
                )
            return _result(
                session,
                output=_completed_session_output_before(session, deadline),
                outcome="timed_out",
                error=TimeoutError(f"agent exceeded {timeout_seconds:g} seconds"),
                cleanup_quiesced=True,
                cleanup_environment=cleanup_environment,
            )
        try:
            output = owner.result()
        except Exception as exc:
            finalized = await finalize_with_retry()
            finish_environment_observation()
            if not finalized:
                raise lifecycle_failure("failed agent cleanup or persistence did not quiesce", primary=exc)
            return _result(
                session,
                output=None,
                outcome="failed",
                error=exc,
                cleanup_quiesced=True,
                cleanup_environment=cleanup_environment,
            )
        finalized = await finalize_with_retry()
        finish_environment_observation()
        if not finalized:
            raise lifecycle_failure("agent cleanup or persistence did not quiesce")
        timed_out = deadline is not None and (turn_finished_at is None or turn_finished_at >= deadline)
        return _result(
            session,
            output=_completed_session_output_before(session, deadline) if timed_out else output,
            outcome="timed_out" if timed_out else "completed",
            error=TimeoutError(f"agent exceeded {timeout_seconds:g} seconds") if timed_out else None,
            cleanup_quiesced=True,
            cleanup_environment=cleanup_environment,
        )
    except asyncio.CancelledError as cancellation:
        abort_failure, terminated, finalized = await stop_once(
            propagate_cancellation=False
        )
        if abort_failure is not None or not terminated or not finalized:
            raise lifecycle_failure(
                "cancelled agent did not reach a quiescent terminal state",
                primary=cancellation,
                abort_failure=abort_failure,
            )
        raise
    except Exception:
        if not owner.done():
            await stop_once(propagate_cancellation=False)
        elif not finalization_succeeded:
            await finalize_with_retry()
        raise

__all__ = [
    "AgentRuntimeLifecycleError",
    "AgentRuntimeResult",
    "revoke_and_abort_environment",
    "run_agent",
    "run_environment_hook",
]
