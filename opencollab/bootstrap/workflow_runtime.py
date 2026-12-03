"""Bootstrap wiring and public entry points for the workflow engine."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from typing import Any

from opencollab.adapters.llm.retry import _with_native_retry_budget_scope
from opencollab.application.async_timeout import (
    await_owned_operation,
    force_task_terminal,
)
from opencollab.application.exception_notes import add_exception_note
from opencollab.application.ports import EventPublisherPort, TracePort
from opencollab.bootstrap._workflow_runtime_discovery import (
    discover_workflows,
    load_workflow_specs,
)
from opencollab.bootstrap._workflow_runtime_execution import (
    run_workflow as _run_workflow_with_integrity,
)
from opencollab.bootstrap._workflow_runtime_manifest import _snapshot_workflow_args
from opencollab.bootstrap._workflow_runtime_session import (
    _WORKFLOW_ENV_OVERRIDE,
    WorkflowSessionFactory,
    build_workflow_context,
)
from opencollab.bootstrap._workflow_runtime_state import (
    DEFAULT_WORKFLOW_CLEANUP_TIMEOUT_SECONDS,
    WORKFLOW_AGENT_PROMPT,
    WorkflowRuntimeResult,
)
from opencollab.bootstrap.agent_profiles import (
    _PROFILE_TOOL_LIMITS,
    resolve_agent_profile,
)
from opencollab.bootstrap.agent_runtime import _environment_abort_failure
from opencollab.bootstrap.environment_profiles import environment_cleanup_timeout
from opencollab.bootstrap.session_factory import build_session

# Allow the owner to finish its bounded quiescence, save, and teardown
# before falling back to environment abort and forced termination.
_OWNER_CLEANUP_GRACE_PHASES = 4

class WorkflowDeadlineExceeded(TimeoutError):
    """The caller-owned workflow wall-clock deadline expired."""

    def __init__(
        self,
        message: str,
        *,
        result: WorkflowRuntimeResult | None = None,
    ) -> None:
        super().__init__(message)
        self.result = result

class WorkflowLifecycleError(RuntimeError):
    """Workflow-owned work failed to reach a terminal state."""

    def __init__(self, message: str, *, runtime_result: WorkflowRuntimeResult | None = None) -> None:
        super().__init__(message)
        self.runtime_result = runtime_result

async def _wait_for_owner(
    owner: asyncio.Task[Any],
    *,
    timeout: float,
) -> tuple[set[asyncio.Task[Any]], set[asyncio.Task[Any]]]:
    return await asyncio.wait({owner}, timeout=timeout)

@_with_native_retry_budget_scope
async def run_workflow(
    spec_or_fn: Any,
    args: dict[str, Any],
    *,
    cfg: dict[str, Any],
    workspace: str | None = None,
    tracer: TracePort | None = None,
    event_sink: EventPublisherPort | None = None,
    budget: int | None = None,
    allow_budget_escape: bool = True,
    max_concurrency: int = 4,
    task_concurrency: int | None = None,
    max_steps: int | None = None,
    system_prompt: str = WORKFLOW_AGENT_PROMPT,
    agent_profile: Any | None = None,
    save_dir: str | None = None,
    manifest_args: dict[str, Any] | None = None,
    trace: bool = True,
    env: Any | None = None,
    cleanup_timeout: float | None = None,
    on_cleanup_started: Callable[[], None] | None = None,
    source_root: str | None = None,
    deadline_monotonic: float | None = None,
    deadline_margin_seconds: float = 120.0,
    return_details: bool = False,
    format_output: Callable[[Any], Any] | None = None,
    cleanup_environment: bool | None = None,
    defer_manifest_completion: bool = False,
    candidate_workspace: Any | None = None,
    run_id: str | None = None,
    llm: Any | None = None,
    session_builder: Callable[..., Any] | None = None,
    limit_mode: str = "environment",
    isolation: str | None = None,
    environment_providers: Any | None = None,
) -> Any:
    """Run through one owned lifecycle with an optional wall-clock deadline."""
    cleanup_timeout = environment_cleanup_timeout(
        cfg, cleanup_timeout, default=DEFAULT_WORKFLOW_CLEANUP_TIMEOUT_SECONDS,
    )
    if isinstance(agent_profile, str):
        agent_profile = resolve_agent_profile(agent_profile)
    if cleanup_environment is None:
        cleanup_environment = env is None
    if save_dir is not None and manifest_args is None:
        manifest_args = _snapshot_workflow_args(args)
    token = _WORKFLOW_ENV_OVERRIDE.set(env)
    deadline_expired = asyncio.Event()
    terminal_result: WorkflowRuntimeResult | None = None
    cancelled_notes: tuple[str, ...] = ()

    async def run_owner() -> Any:
        nonlocal terminal_result, cancelled_notes
        tools_token = _PROFILE_TOOL_LIMITS.set(
            None if agent_profile is None else agent_profile.tool_limits
        )
        try:
            return await _run_workflow_with_integrity(
                spec_or_fn,
                args,
                cfg=cfg,
                workspace=workspace,
                tracer=tracer,
                event_sink=event_sink,
                budget=budget,
                allow_budget_escape=allow_budget_escape,
                max_concurrency=max_concurrency,
                task_concurrency=task_concurrency,
                max_steps=max_steps,
                system_prompt=system_prompt,
                agent_profile=agent_profile,
                llm=llm,
                session_builder=session_builder,
                limit_mode=limit_mode,
                isolation=isolation, environment_providers=environment_providers,
                candidate_workspace=candidate_workspace,
                run_id=run_id,
                save_dir=save_dir,
                manifest_args=manifest_args,
                trace=trace,
                cleanup_timeout=cleanup_timeout,
                on_cleanup_started=on_cleanup_started,
                env=env,
                source_root=source_root,
                deadline_monotonic=deadline_monotonic,
                deadline_expired=deadline_expired,
                deadline_margin_seconds=deadline_margin_seconds,
                return_details=return_details,
                format_output=format_output,
                cleanup_environment=cleanup_environment,
                defer_manifest_completion=defer_manifest_completion,
            )
        except BaseException as failure:
            attached = getattr(failure, "runtime_result", None)
            if isinstance(attached, WorkflowRuntimeResult):
                terminal_result = attached
            if isinstance(failure, asyncio.CancelledError):
                cancelled_notes = tuple(getattr(failure, "__notes__", ()))
            raise
        finally:
            _PROFILE_TOOL_LIMITS.reset(tools_token)

    owner = asyncio.create_task(run_owner())
    stop_task: asyncio.Task[tuple[BaseException | None, bool]] | None = None

    async def stop_owned(cancellation: asyncio.CancelledError) -> tuple[BaseException | None, bool]:
        if not owner.done():
            owner.cancel(*cancellation.args)

        # The integrity runtime already owns session quiescence, persistence,
        # environment abort, and diagnostic notes. Give that lifecycle its full
        # multi-phase cleanup envelope to finish before using the
        # injected-environment fallback.
        done, _pending = await asyncio.wait(
            {owner}, timeout=cleanup_timeout * _OWNER_CLEANUP_GRACE_PHASES
        )
        abort_failure = None
        environment_deferred = terminal_result is not None and terminal_result.environment_cleanup_deferred
        if cleanup_environment and env is not None and not environment_deferred and not getattr(env, "revoked", False):
            abort_failure = await _environment_abort_failure(env, cleanup_timeout)
        terminal = bool(done) or await force_task_terminal(owner, timeout=cleanup_timeout)
        return abort_failure, terminal

    async def stop_once(
        cancellation: asyncio.CancelledError,
        *,
        propagate_cancellation: bool,
    ) -> tuple[BaseException | None, bool]:
        nonlocal stop_task
        if stop_task is None:
            stop_task = asyncio.create_task(stop_owned(cancellation))
        return await await_owned_operation(
            stop_task,
            propagate_cancellation=propagate_cancellation,
        )

    try:
        if deadline_monotonic is None:
            return await asyncio.shield(owner)
        remaining = max(0.0, deadline_monotonic - asyncio.get_running_loop().time())
        done, pending = await _wait_for_owner(owner, timeout=remaining)
        if not pending:
            finished_result = owner.result()
            if not deadline_expired.is_set():
                return finished_result
        deadline_expired.set()
        deadline_cancellation = asyncio.CancelledError(
            "workflow wall-clock deadline expired"
        )
        abort_failure, terminated = await stop_once(
            deadline_cancellation,
            propagate_cancellation=True,
        )
        if abort_failure is not None or not terminated:
            failure = WorkflowLifecycleError(
                "timed-out workflow did not reach a quiescent terminal state", runtime_result=terminal_result,
            )
            deadline_error = WorkflowDeadlineExceeded(str(deadline_cancellation), result=terminal_result)
            failure.__context__ = deadline_error
            raise failure from (abort_failure if abort_failure is not None else deadline_error)
        deadline_result = terminal_result
        try:
            late_result = owner.result()
            if isinstance(late_result, WorkflowRuntimeResult):
                deadline_result = late_result
        except asyncio.CancelledError as inner:
            attached = getattr(inner, "runtime_result", None)
            if deadline_result is None and isinstance(attached, WorkflowRuntimeResult):
                deadline_result = attached
            notes = cancelled_notes or tuple(getattr(inner, "__notes__", ()))
            if notes:
                failure = WorkflowLifecycleError(
                    "timed-out workflow reported a cleanup or persistence failure",
                    runtime_result=deadline_result,
                )
                for note in notes:
                    add_exception_note(failure, note)
                raise failure from inner
        except BaseException as inner:
            raise WorkflowLifecycleError(
                "timed-out workflow failed while reaching its terminal state", runtime_result=terminal_result,
            ) from inner
        raise WorkflowDeadlineExceeded(
            "workflow wall-clock deadline expired",
            result=deadline_result,
        )
    except asyncio.CancelledError as cancellation:
        abort_failure, terminated = await stop_once(
            cancellation, propagate_cancellation=False
        )
        if abort_failure is not None or not terminated:
            failure = WorkflowLifecycleError(
                "cancelled workflow did not reach a quiescent terminal state", runtime_result=terminal_result,
            )
            if abort_failure is not None:
                add_exception_note(
                    failure, f"environment abort also failed: {type(abort_failure).__name__}: {abort_failure}",
                )
            raise failure from cancellation
        if owner.done():
            try:
                late_result = owner.result()
                if isinstance(late_result, WorkflowRuntimeResult):
                    terminal_result = late_result
            except asyncio.CancelledError as inner:
                for note in cancelled_notes or getattr(inner, "__notes__", ()):
                    add_exception_note(cancellation, note)
            except BaseException as inner:
                attached = getattr(inner, "runtime_result", None)
                if isinstance(attached, WorkflowRuntimeResult):
                    terminal_result = attached
                add_exception_note(
                    cancellation,
                    "workflow owner also failed during cancellation: "
                    f"{type(inner).__name__}: {inner}"
                )
        if terminal_result is not None:
            cancellation.runtime_result = terminal_result  # type: ignore[attr-defined]
        raise cancellation
    finally:
        _WORKFLOW_ENV_OVERRIDE.reset(token)

__all__ = [
    "WORKFLOW_AGENT_PROMPT",
    "WorkflowDeadlineExceeded",
    "WorkflowLifecycleError",
    "WorkflowRuntimeResult",
    "WorkflowSessionFactory",
    "build_session",
    "build_workflow_context",
    "discover_workflows",
    "load_workflow_specs",
    "run_workflow",
]
