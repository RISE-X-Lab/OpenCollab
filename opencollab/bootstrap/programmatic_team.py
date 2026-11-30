"""Team-mode programmatic composition entry point."""

from __future__ import annotations

import asyncio
import logging
import os
import uuid
from collections.abc import Awaitable, Callable, Mapping
from pathlib import Path
from typing import Any, Literal

from opencollab.adapters.env import Environment
from opencollab.adapters.trace import Tracer
from opencollab.application.async_timeout import CallerTimeoutError, await_owned_operation, consume_task_result
from opencollab.application.exception_notes import add_exception_note
from opencollab.application.scheduler import Scheduler
from opencollab.application.scheduler_types import SchedulerTurnError
from opencollab.bootstrap import programmatic as _programmatic
from opencollab.bootstrap.environment_profiles import environment_cleanup_timeout
from opencollab.bootstrap.isolation import prepare_scheduler
from opencollab.bootstrap.programmatic import (
    DEFAULT_TEAM_CLEANUP_TIMEOUT_SECONDS,
    ProgrammaticResult,
)
from opencollab.bootstrap.runtime_context import build_runtime_context
from opencollab.bootstrap.session_factory import SESSION_MAX_STEPS
from opencollab.bootstrap.team_config import load_team_config
from opencollab.domain.session import SessionPhase

logger = logging.getLogger(__name__)


class _TeamDeadlineExceeded(CallerTimeoutError):
    def __init__(self, output: str | None = None) -> None:
        super().__init__()
        self.output = output


class _TeamPreparationDeadlineExceeded(CallerTimeoutError):
    def __init__(self, *, quiesced: bool = False) -> None:
        super().__init__("team wall-clock deadline expired during preparation")
        self.quiesced = quiesced


async def _prepare_team_scheduler(
    prepare: Callable[[asyncio.Event], Awaitable[Scheduler]], deadline: float | None, *, cleanup_timeout: float,
) -> Scheduler:
    remaining = None if deadline is None else deadline - asyncio.get_running_loop().time()
    if remaining is not None and remaining <= 0:
        raise _TeamPreparationDeadlineExceeded(quiesced=True)

    stop_requested = asyncio.Event()

    async def prepare_owned() -> tuple[Scheduler | None, BaseException | None]:
        try:
            return await prepare(stop_requested), None
        except (Exception, asyncio.CancelledError) as exc:
            return None, exc

    owner = asyncio.create_task(prepare_owned())

    async def stop(primary: BaseException, *, propagate_cancellation: bool) -> bool:
        stop_requested.set()
        if isinstance(primary, asyncio.CancelledError):
            owner.cancel(*primary.args)
        else:
            owner.cancel()

        async def release_unstarted() -> bool:
            try:
                scheduler, failure = await asyncio.shield(owner)
            except asyncio.CancelledError:
                if owner.cancelled():
                    return True
                raise
            if scheduler is not None:
                try:
                    await scheduler.cleanup(cleanup_timeout=cleanup_timeout)
                except (Exception, asyncio.CancelledError) as exc:
                    note = f"stopped Team cleanup also failed: {type(exc).__name__}: {exc}"
                    add_exception_note(primary, note)
                    logger.warning("%s", note)
                    return False
            if failure is None:
                return True
            notes = getattr(failure, "__notes__", ())
            for note in notes:
                add_exception_note(primary, note)
                logger.warning("%s", note)
            if isinstance(failure, asyncio.CancelledError):
                return not notes
            note = f"stopped Team preparation also failed: {type(failure).__name__}: {failure}"
            add_exception_note(primary, note)
            logger.warning("%s", note)
            return False

        cleanup = asyncio.create_task(release_unstarted())
        cleanup.add_done_callback(consume_task_result)
        done, _ = await await_owned_operation(
            asyncio.wait({cleanup}, timeout=cleanup_timeout), propagate_cancellation=propagate_cancellation,
        )
        return bool(done) and cleanup.result()

    try:
        done, _ = await asyncio.wait({owner}, timeout=remaining)
    except asyncio.CancelledError as exc:
        await stop(exc, propagate_cancellation=False)
        raise
    if done:
        scheduler, failure = owner.result()
        if failure is not None:
            raise failure
        assert scheduler is not None
        return scheduler
    timeout = _TeamPreparationDeadlineExceeded()
    timeout.quiesced = await stop(timeout, propagate_cancellation=True)
    raise timeout


async def _stop_team_turn(
    scheduler: Scheduler, owner: asyncio.Task[str], cancellation: asyncio.CancelledError,
    *, cleanup_timeout: float, propagate_cancellation: bool,
) -> None:
    scheduler.request_shutdown()
    owner.cancel(*cancellation.args)
    owner.add_done_callback(consume_task_result)
    try:
        await await_owned_operation(
            scheduler.cleanup(cleanup_timeout=cleanup_timeout), propagate_cancellation=propagate_cancellation,
        )
    except Exception as exc:
        add_exception_note(cancellation, f"scheduler cleanup also failed: {type(exc).__name__}: {exc}")


async def _run_team_turn(
    scheduler: Scheduler, prompt: str, timeout: float | None, *, cleanup_timeout: float,
) -> str:
    if timeout is not None and timeout <= 0:
        raise _TeamDeadlineExceeded

    turn_cancellation: asyncio.CancelledError | None = None

    async def run_turn() -> str:
        nonlocal turn_cancellation
        try:
            return await scheduler.run(prompt)
        except asyncio.CancelledError as exc:
            # Python 3.10 may reconstruct the exception at the Task boundary.
            turn_cancellation = exc
            raise

    owner = asyncio.create_task(run_turn())
    try:
        done, _ = await asyncio.wait({owner}, timeout=timeout)
    except asyncio.CancelledError as cancellation:
        await _stop_team_turn(
            scheduler, owner, cancellation, cleanup_timeout=cleanup_timeout, propagate_cancellation=False,
        )
        raise
    if done:
        if turn_cancellation is not None:
            raise turn_cancellation
        return owner.result()

    output = scheduler.accepted_public_turn_answer(0)
    cancellation = asyncio.CancelledError("team wall-clock deadline expired")
    await _stop_team_turn(
        scheduler, owner, cancellation, cleanup_timeout=cleanup_timeout, propagate_cancellation=True,
    )
    raise _TeamDeadlineExceeded(output) from cancellation


async def run_team(
    *,
    prompt: str,
    config: Mapping[str, Any],
    workspace: str,
    team_config_path: str | os.PathLike[str] | None,
    max_tokens: int,
    timeout: float | None,
    cleanup_timeout: float | None = None,
    artifacts: Path | None,
    trace: bool,
    use_worktrees: bool,
    isolation: str | None = None,
    environment_providers: Mapping[str, Any] | None = None,
    prebuild_team: bool = False,
    allow_unisolated_shell: bool | None = None,
    max_steps: int | None = SESSION_MAX_STEPS,
    serialize_turns: bool = False,
    environment: Environment | None = None,
    record_delivery_tree: bool = False,
    budget_explicit: bool = False,
    run_id: str | None = None,
) -> ProgrammaticResult:
    """Run one scheduler turn with bounded team cleanup.

    See ``build_scheduler`` for roster, step-limit and serialization settings.
    Programmatic runs disable human questions. ``allow_unisolated_shell``
    independently authorizes commands outside an OS sandbox.

    ``environment`` supplies the agents' execution workspace. ``workspace``
    anchors local configuration, skills, the repository map and session storage.
    """
    loop = asyncio.get_running_loop()
    deadline = None if timeout is None else loop.time() + timeout
    workflow_cleanup_timeout = environment_cleanup_timeout(config, cleanup_timeout, default=2.0)
    cleanup_timeout = environment_cleanup_timeout(config, cleanup_timeout, default=DEFAULT_TEAM_CLEANUP_TIMEOUT_SECONDS)
    team_config = load_team_config(workspace, path=team_config_path)
    if team_config.role_budgets and budget_explicit:
        raise ValueError(
            "the team file declares per-role token budgets; drop budget= from "
            "this call, or remove the budgets from the file"
        )
    run_config = dict(config)
    run_config["budget"] = (
        sum(team_config.role_budgets.values()) if team_config.role_budgets else max_tokens
    )
    context = build_runtime_context(workspace, run_config, trace=False)
    _programmatic._claim_artifacts(artifacts)
    # Use one run id across trajectories, ``team.json``, and the result.
    run_id = run_id if run_id is not None else f"team-{uuid.uuid4().hex}"
    if artifacts is not None and trace:
        context.tracer = Tracer(
            run_id=run_id,
            output_dir=str(artifacts),
            filename="trajectory.jsonl",
        )
    async def prepare(stop_requested: asyncio.Event) -> Scheduler:
        return await prepare_scheduler(
            context, builder=_programmatic.build_scheduler, isolation=isolation,
            environment_providers=environment_providers,
            stop_requested=stop_requested,
            workflow_cleanup_timeout=workflow_cleanup_timeout,
            cleanup_timeout=cleanup_timeout,
            use_worktrees=use_worktrees,
            # Programmatic runs cannot answer ``ask_user``. The caller separately
            # chooses whether to allow an unsandboxed shell.
            interactive=False,
            allow_unisolated_shell=allow_unisolated_shell,
            auto_save=artifacts is not None,
            team_config_path=team_config_path,
            resolved_team_config=team_config,
            save_dir=artifacts,
            prebuild_team=prebuild_team,
            max_steps=max_steps,
            serialize_turns=serialize_turns,
            environment=environment,
            record_delivery_tree=record_delivery_tree,
            run_id=run_id,
        )

    try:
        scheduler = await _prepare_team_scheduler(prepare, deadline, cleanup_timeout=cleanup_timeout)
    except BaseException as exc:
        tracer_failure = _programmatic._close_tracer(context.tracer)
        if tracer_failure is not None:
            add_exception_note(
                exc,
                "team tracer close also failed: "
                f"{type(tracer_failure).__name__}: {tracer_failure}",
            )
        if isinstance(exc, _TeamPreparationDeadlineExceeded):
            _programmatic._verify_artifact_claim(artifacts)
            quiesced = exc.quiesced and tracer_failure is None
            return ProgrammaticResult(
                output=None, status="stopped", reason="timeout", tokens=0, artifacts=artifacts, error=exc,
                metrics={"run_id": run_id, "steps": 0, "sessions": 0, **_programmatic._quiescence_metrics(
                    session_quiesced=quiesced, environment_owned=environment is None,
                    environment_cleanup_quiesced=quiesced if environment is None else None,
                    environment_quiesced=quiesced if environment is None else None,
                )},
            )
        raise
    output: str | None = None
    status: Literal["completed", "stopped", "failed"] = "completed"
    reason: str | None = None
    failure: BaseException | None = None
    cancellation: asyncio.CancelledError | None = None
    wind_down_failure: BaseException | None = None
    try:
        try:
            remaining = None if deadline is None else deadline - loop.time()
            output = await _run_team_turn(scheduler, prompt, remaining, cleanup_timeout=cleanup_timeout)
        except asyncio.TimeoutError as exc:
            if isinstance(exc, _TeamDeadlineExceeded):
                output = exc.output
            status = "stopped"
            reason = "timeout"
            failure = exc
        except SchedulerTurnError as exc:
            output = exc.partial_answer
            status = (
                "stopped"
                if exc.phase is SessionPhase.STOPPED
                else "failed"
            )
            reason = exc.terminal_reason or exc.phase.value
            failure = exc
        except asyncio.CancelledError as exc:
            cancellation = exc
        except Exception as exc:
            status = "failed"
            reason = str(exc) or type(exc).__name__
            failure = exc
        if status == "completed":
            lead = scheduler.lead_session
            phase = getattr(getattr(lead, "phase", None), "value", None)
            terminal_reason = getattr(getattr(lead, "state", None), "terminal_reason", None)
            if phase == "stopped":
                status = "stopped"
                reason = terminal_reason
            elif phase == "error":
                status = "failed"
                reason = terminal_reason or "team failed"
    finally:
        cleanup_failure: BaseException | None = None
        try:
            await scheduler.cleanup(cleanup_timeout=cleanup_timeout)
        except BaseException as exc:
            cleanup_failure = exc
        tracer_failure = _programmatic._close_tracer(context.tracer)
        if cancellation is None:
            cancellation = next(
                (
                    exc for exc in (cleanup_failure, tracer_failure)
                    if isinstance(exc, asyncio.CancelledError)
                ),
                None,
            )
        if cancellation is not None:
            if cleanup_failure is not None and cleanup_failure is not cancellation:
                add_exception_note(
                    cancellation,
                    "team cleanup also failed: "
                    f"{type(cleanup_failure).__name__}: {cleanup_failure}"
                )
            if tracer_failure is not None and tracer_failure is not cancellation:
                add_exception_note(
                    cancellation,
                    "team trace also failed: "
                    f"{type(tracer_failure).__name__}: {tracer_failure}"
                )
            raise cancellation
        for exc in (cleanup_failure, tracer_failure):
            if exc is not None and not isinstance(exc, Exception):
                raise exc
        lifecycle_failure = cleanup_failure or tracer_failure
        if lifecycle_failure is not None:
            if failure is not None:
                if cleanup_failure is not None:
                    add_exception_note(
                        failure,
                        "team cleanup also failed: "
                        f"{type(cleanup_failure).__name__}: {cleanup_failure}",
                    )
                if tracer_failure is not None:
                    add_exception_note(
                        failure,
                        "team trace also failed: "
                        f"{type(tracer_failure).__name__}: {tracer_failure}",
                    )
            elif cleanup_failure is not None and tracer_failure is not None:
                add_exception_note(
                    cleanup_failure,
                    "team trace also failed: "
                    f"{type(tracer_failure).__name__}: {tracer_failure}",
                )
            # Keep the execution result and its cost when wind-down fails.
            # Settlement remains unverified until cleanup and tracing succeed.
            wind_down_failure = lifecycle_failure

    if wind_down_failure is not None and failure is None:
        status = "failed"
        reason = (
            "team cleanup or trajectory persistence failed: "
            f"{type(wind_down_failure).__name__}: {wind_down_failure}"
        )

    _programmatic._verify_artifact_claim(artifacts)
    if artifacts is not None:
        _programmatic._require_json_object(artifacts / "team.json", "team manifest")
    lead = scheduler.lead_session
    entry_patch = getattr(scheduler, "entry_patch_path", None)
    entry_environment = getattr(lead, "env", None)
    if entry_patch and entry_patch == getattr(entry_environment, "workspace", None):
        entry_patch = getattr(entry_environment, "exported_workspace", None) or entry_patch
    return ProgrammaticResult(
        output=output,
        status=status,
        reason=reason,
        tokens=scheduler.used_tokens,
        artifacts=artifacts,
        error=failure or wind_down_failure,
        metrics={
            "run_id": run_id,
            "steps": int(getattr(lead, "step_count", 0)),
            "sessions": len(scheduler.table.entries),
            **({"entry_patch": entry_patch} if entry_patch else {}),
            **({"tree_snapshots": [dict(row) for row in scheduler.delivery_tree_snapshots]}
               if record_delivery_tree else {}),
            # Cleanup also persists the terminal snapshot and releases owned
            # worktrees. Any wind-down failure leaves settlement unverified.
            **_programmatic._quiescence_metrics(
                session_quiesced=wind_down_failure is None,
                environment_owned=environment is None,
                environment_cleanup_quiesced=(
                    None if environment is not None else wind_down_failure is None
                ),
                environment_quiesced=(
                    None if environment is not None else wind_down_failure is None
                ),
            ),
        },
        agent_failures=_programmatic._team_agent_failures(scheduler),
    )
