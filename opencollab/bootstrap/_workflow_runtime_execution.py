"""Workflow entry-point execution and failure arbitration."""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Callable
from contextlib import ExitStack
from typing import Any, Literal

from opencollab.adapters.trace import Tracer
from opencollab.application.ports import EventPublisherPort, TracePort
from opencollab.application.workflow import WorkflowBudgetExceeded
from opencollab.application.workflow_registry import WorkflowSpec
from opencollab.bootstrap._workflow_runtime_cleanup import (
    _add_failure_note,
    _await_owned_with_cancellation,
    _close_tracer_capture,
    _defer_owned_environment_cleanup,
    _inspect_tracer,
    _merge_failure,
    _persist_workflow_manifest,
    _positive_cleanup_timeout,
    _quiesce_and_finalize_workflow_context,
    _session_persistence_errors,
    _sticky_tracer_failure,
)
from opencollab.bootstrap._workflow_runtime_manifest import _snapshot_workflow_args
from opencollab.bootstrap._workflow_runtime_session import _resolve_spec_fn, build_workflow_context
from opencollab.bootstrap._workflow_runtime_state import (
    DEFAULT_WORKFLOW_CLEANUP_TIMEOUT_SECONDS,
    WORKFLOW_AGENT_PROMPT,
    WorkflowRuntimeResult,
)
from opencollab.bootstrap.session_factory import ORCHESTRATION_FILENAME


def _note_failure(primary: BaseException, label: str, failure: BaseException | None) -> None:
    if failure is not None:
        _add_failure_note(primary, f"{label}: {type(failure).__name__}: {failure}")

def _runtime_result(
    ctx: Any,
    *,
    output: Any,
    name: str,
    stop_reason: Literal["budget_exceeded"] | None,
    evidence_complete: bool,
    body_returned_before_deadline: bool,
    environment_cleanup_owner: asyncio.Task[None] | None,
    startup_cleanup_deferred: bool,
) -> WorkflowRuntimeResult:
    sessions = tuple(ctx.sessions)
    tokens = ctx.budget.spent()
    return WorkflowRuntimeResult(
        output=output,
        name=name,
        tokens=tokens,
        sessions=len(sessions),
        steps=sum(int(getattr(session, "step_count", 0)) for session in sessions),
        markup_recovered=sum(
            int(getattr(session, "markup_recovered", 0))
            for session in sessions
        ),
        agent_failures=ctx.agent_failures,
        stop_reason=stop_reason,
        evidence_complete=evidence_complete,
        body_returned_before_deadline=body_returned_before_deadline,
        environment_cleanup_owner=environment_cleanup_owner,
        startup_cleanup_deferred=startup_cleanup_deferred,
    )

def _attach_runtime_result(
    error: BaseException | None,
    result: WorkflowRuntimeResult,
) -> None:
    if error is not None:
        error.runtime_result = result  # type: ignore[attr-defined]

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
    cleanup_timeout: float = DEFAULT_WORKFLOW_CLEANUP_TIMEOUT_SECONDS,
    on_cleanup_started: Callable[[], None] | None = None,
    env: Any | None = None,
    source_root: str | None = None,
    deadline_monotonic: float | None = None,
    deadline_expired: asyncio.Event | None = None,
    deadline_margin_seconds: float = 120.0,
    return_details: bool = False,
    format_output: Callable[[Any], Any] | None = None,
    cleanup_environment: bool = True,
    defer_manifest_completion: bool = False,
    candidate_workspace: Any | None = None,
    run_id: str | None = None,
    llm: Any | None = None,
    session_builder: Callable[..., Any] | None = None,
    limit_mode: str = "environment",
    isolation: str | None = None,
    environment_providers: Any | None = None,
) -> Any:
    """Run one workflow and return only after cleanup and evidence persistence."""
    cleanup_timeout = _positive_cleanup_timeout(cleanup_timeout)
    if save_dir is not None and manifest_args is None:
        manifest_args = _snapshot_workflow_args(args)
    fn = _resolve_spec_fn(spec_or_fn)
    metadata = (
        spec_or_fn
        if isinstance(spec_or_fn, WorkflowSpec)
        else getattr(fn, "__workflow_spec__", None)
    )
    name = (
        metadata.name
        if isinstance(metadata, WorkflowSpec)
        else getattr(fn, "__name__", "workflow")
    )
    run_id = getattr(tracer, "run_id", None) or run_id or f"workflow-{uuid.uuid4().hex}"
    owns_tracer = tracer is None and save_dir is not None and trace
    if owns_tracer:
        # Join each run to ``workflow.json`` through its unique id.
        tracer = Tracer(
            run_id=run_id,
            output_dir=save_dir,
            filename=ORCHESTRATION_FILENAME,
        )

    try:
        ctx = build_workflow_context(
            cfg=cfg,
            workspace=workspace,
            tracer=tracer,
            event_sink=event_sink,
            budget=budget,
            max_concurrency=max_concurrency,
            task_concurrency=task_concurrency,
            max_steps=max_steps,
            system_prompt=system_prompt,
            agent_profile=agent_profile,
            llm=llm,
            session_builder=session_builder,
            limit_mode=limit_mode,
            isolation=isolation, environment_providers=environment_providers,
            run_id=run_id,
            candidate_workspace=candidate_workspace,
            save_dir=save_dir,
            env=env,
            source_root=source_root,
            deadline_monotonic=deadline_monotonic,
            deadline_margin_seconds=deadline_margin_seconds,
        )
        ctx._cleanup_environment = cleanup_environment
        ctx._candidate_cleanup_timeout = cleanup_timeout
        ctx._budget_escape_state.allowed = allow_budget_escape
    except BaseException as exc:
        close_failure = _close_tracer_capture(tracer) if owns_tracer else None
        _note_failure(exc, "owned workflow tracer close also failed", close_failure)
        raise

    result: Any = None
    body_returned_before_deadline = False
    stop_reason: Literal["budget_exceeded"] | None = None
    workflow_failure: BaseException | None = None
    cancellation: asyncio.CancelledError | None = None
    imports = ExitStack()
    ctx._workflow_imports = imports
    loop = asyncio.get_running_loop()
    expired_before_body = deadline_monotonic is not None and loop.time() >= deadline_monotonic
    try:
        if expired_before_body:
            if deadline_expired is not None:
                deadline_expired.set()
        else:
            result = await ctx._run_workflow_body(fn, args)
            body_returned_before_deadline = deadline_monotonic is None or loop.time() < deadline_monotonic
    except WorkflowBudgetExceeded as exc:
        stop_reason = "budget_exceeded"
        result = {
            "status": "budget_exceeded",
            "error": str(exc),
            "budget_total": ctx.budget.total,
        }
    except BaseException as exc:
        workflow_failure = exc
        if isinstance(exc, asyncio.CancelledError):
            cancellation = exc

    try:
        if on_cleanup_started is not None:
            on_cleanup_started()
        cleanup_failure: BaseException | None = None
        cleanup_succeeded = False
        startup_cleanup_deferred = False
        lingering: tuple[asyncio.Future[Any], ...] = ()
        cleanup_task = asyncio.create_task(
            _quiesce_and_finalize_workflow_context(ctx, timeout=cleanup_timeout)
        )
        try:
            cleanup_result, cleanup_cancellation = await _await_owned_with_cancellation(cleanup_task)
            cleanup_succeeded = cleanup_result.succeeded
            lingering = cleanup_result.lingering
            cleanup_failure = cleanup_result.failure
            startup_cleanup_deferred = cleanup_result.startup_deferred
            cancellation = cancellation or cleanup_cancellation
        except BaseException as exc:
            cleanup_failure = exc

        environment_cleanup_owner = None
        if cleanup_environment:
            environment_cleanup_owner = _defer_owned_environment_cleanup(env, lingering, timeout=cleanup_timeout)
        tracer_failure = _close_tracer_capture(tracer) if owns_tracer else None
        tracer_write_error, tracer_dropped_steps, inspection_failure = _inspect_tracer(tracer)
        tracer_failure = _merge_failure(
            tracer_failure,
            inspection_failure or _sticky_tracer_failure(
                tracer_write_error, tracer_dropped_steps, error_number=getattr(tracer, "write_error_errno", None),
            ),
            note_prefix="workflow trace also failed",
        )

        if stop_reason == "budget_exceeded":
            result["tokens_spent"] = ctx.budget.spent()
        output_format_failed = False
        if (
            format_output is not None and not expired_before_body and workflow_failure is None and cancellation is None
            and cleanup_failure is None and cleanup_succeeded and tracer_failure is None
        ):
            try:
                result = format_output(result)
            except Exception as exc:
                workflow_failure = exc
                output_format_failed = True
    finally:
        ctx._workflow_imports = None
        imports.close()

    timed_out = expired_before_body or (deadline_expired is not None and deadline_expired.is_set())
    if cancellation is not None or (timed_out and workflow_failure is None):
        terminal_status: Literal["completed", "stopped", "failed"] = "stopped"
        terminal_reason = "timeout" if timed_out else "cancelled"
        failure_type = type(cancellation).__name__ if cancellation is not None else None
    elif workflow_failure is not None:
        terminal_status = "failed"
        terminal_reason = "output_format_failed" if output_format_failed else "workflow_exception"
        failure_type = type(workflow_failure).__name__
    elif stop_reason is not None:
        terminal_status = "stopped"
        terminal_reason = stop_reason
        failure_type = None
    elif startup_cleanup_deferred:
        terminal_status = "failed"
        terminal_reason = "environment_setup_incomplete"
        failure_type = None
    else:
        terminal_status = "completed"
        terminal_reason = None
        failure_type = None
    requested_manifest = save_dir is not None
    pre_manifest_evidence_complete = (
        cleanup_failure is None
        and cleanup_succeeded
        and tracer_failure is None
    )

    def record_publication_timeout() -> bool:
        if deadline_expired is None or deadline_monotonic is None or deadline_expired.is_set():
            return False
        # Synchronous publication can finish before the waiting timer runs.
        if asyncio.get_running_loop().time() < deadline_monotonic:
            return False
        deadline_expired.set()
        return True

    manifest_error = None
    if (
        requested_manifest
        and cleanup_failure is None
        and (cleanup_succeeded or startup_cleanup_deferred)
    ):
        manifest_error = _persist_workflow_manifest(
            save_dir,
            run_id=run_id,
            name=name,
            args=manifest_args if manifest_args is not None else args,
            ctx=ctx,
            tracer=tracer,
            tracer_failure=tracer_failure,
            tracer_write_error=tracer_write_error,
            tracer_dropped_steps=tracer_dropped_steps,
            status=terminal_status,
            reason=terminal_reason,
            failure_type=failure_type,
            evidence_complete=(
                pre_manifest_evidence_complete
                and not defer_manifest_completion
            ),
            check_deadline=(
                record_publication_timeout
                if pre_manifest_evidence_complete and cancellation is None and workflow_failure is None else None
            ),
        )

    evidence_complete = (
        pre_manifest_evidence_complete
        and (not requested_manifest or manifest_error is None)
    )
    runtime_result = _runtime_result(
        ctx,
        output=result,
        name=name,
        stop_reason=stop_reason,
        evidence_complete=evidence_complete,
        body_returned_before_deadline=body_returned_before_deadline,
        environment_cleanup_owner=environment_cleanup_owner,
        startup_cleanup_deferred=startup_cleanup_deferred,
    )
    _attach_runtime_result(cancellation, runtime_result)
    _attach_runtime_result(workflow_failure, runtime_result)

    cleanup_detail = (
        "session or workspace teardown exceeded its cleanup deadline"
        if lingering else "final snapshot or environment abort failed"
    )
    if cleanup_failure is None and not cleanup_succeeded:
        persistence_error = next(_session_persistence_errors(ctx), None)
        if persistence_error is not None:
            cleanup_failure = RuntimeError(f"{cleanup_detail}: {persistence_error}")
            cleanup_failure.__cause__ = persistence_error
    if cancellation is not None:
        _note_failure(cancellation, "workflow cleanup also failed", cleanup_failure)
        if cleanup_failure is None and not cleanup_succeeded and not startup_cleanup_deferred:
            _add_failure_note(
                cancellation,
                f"workflow cleanup also failed: {cleanup_detail}",
            )
        _note_failure(cancellation, "workflow manifest persistence also failed", manifest_error)
        _note_failure(cancellation, "workflow trace also failed", tracer_failure)
        raise cancellation
    if cleanup_failure is not None:
        failure = RuntimeError("technical workflow cleanup failed")
        _attach_runtime_result(failure, runtime_result)
        failure.__context__ = workflow_failure
        _note_failure(failure, "workflow execution also failed", workflow_failure)
        _note_failure(failure, "workflow manifest persistence also failed", manifest_error)
        _note_failure(failure, "workflow trace also failed", tracer_failure)
        raise failure from cleanup_failure
    if not cleanup_succeeded:
        failure = RuntimeError(f"technical workflow cleanup failed: {cleanup_detail}")
        _attach_runtime_result(failure, runtime_result)
        _note_failure(failure, "workflow manifest persistence also failed", manifest_error)
        _note_failure(failure, "workflow trace also failed", tracer_failure)
        raise failure from workflow_failure
    if workflow_failure is not None:
        _note_failure(workflow_failure, "workflow manifest persistence also failed", manifest_error)
        _note_failure(workflow_failure, "workflow trace also failed", tracer_failure)
        raise workflow_failure
    if manifest_error is not None:
        failure = RuntimeError("technical workflow manifest persistence failed")
        _note_failure(failure, "workflow trace also failed", tracer_failure)
        raise failure from manifest_error
    if tracer_failure is not None:
        raise RuntimeError("technical workflow trace failed: orchestration evidence is incomplete") from tracer_failure
    if return_details:
        return runtime_result
    return result
