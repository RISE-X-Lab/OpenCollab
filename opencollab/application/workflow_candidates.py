"""Isolated candidate execution for :class:`WorkflowContext`."""

from __future__ import annotations

import asyncio
import inspect
import os
from collections.abc import Awaitable, Callable, Mapping, Sequence
from contextlib import ExitStack
from dataclasses import dataclass, replace
from typing import Any

from opencollab.application._session_run_shared import _BUDGET_EXCEEDED_PREFIX, _REQUEST_BUDGET_REFUSAL_PREFIX
from opencollab.application.async_timeout import CallerTimeoutError, await_owned_operation, consume_task_result
from opencollab.application.exception_notes import add_exception_note
from opencollab.application.session_lifecycle import _settled_session_output_before, close_session_resources
from opencollab.application.workflow_budget import _BudgetLease
from opencollab.domain.session import SessionPhase


def _candidate_budget_total(budget: int | None, limit_mode: str = "environment") -> int | None:
    if (
        limit_mode == "environment"
        and os.environ.get("OPENCOLLAB_UNBOUNDED_LIMITS", "").strip().lower() in {"1", "true"}
    ):
        return None
    return budget

async def _wait_for_candidate_cleanup(lease: _BudgetLease) -> None:
    """Drain this candidate's turn tasks and session-owned cleanup."""
    current = asyncio.current_task()
    saw_empty = False
    while True:
        owned = {
            *(lease.pending_tasks or ()),
            *(
                task
                for session in lease.sessions
                for task in getattr(session, "pending_cleanup_tasks", ())
                if isinstance(task, asyncio.Future)
            ),
        }
        pending = {task for task in owned if not task.done() and task is not current}
        if not pending:
            if saw_empty:
                return
            saw_empty = True
        else:
            saw_empty = False
            await asyncio.gather(*(asyncio.shield(task) for task in pending), return_exceptions=True)
        # Finishing turn tasks and callbacks can register new session cleanup.
        await asyncio.sleep(0)

@dataclass(frozen=True, slots=True)
class CandidateRun:
    """One isolated agent result with its complete candidate evidence."""

    label: str
    output: str | dict[str, Any] | None
    diff: str
    test_records: tuple[dict[str, Any], ...]
    verified_targets: tuple[str, ...]
    lifecycle_errors: tuple[str, ...] = ()
    source_revision: str | None = None
    delivery_diff: str | None = None
    delivery_paths: tuple[str, ...] = ()
    delivery_source_diff: str | None = None
    initial_budget_refusal: str | None = None

    @property
    def effective_diff(self) -> str:
        if self.delivery_diff is None or self.delivery_source_diff != self.diff:
            return self.diff
        return self.delivery_diff

def _initial_budget_refusal(session: Any) -> str | None:
    state = getattr(session, "state", None)
    reason = getattr(state, "terminal_reason", None)
    if (
        getattr(state, "phase", None) is SessionPhase.STOPPED
        and getattr(state, "step_count", None) == 0
        and getattr(state, "used_tokens", None) == 0
        and isinstance(reason, str)
        and reason.startswith((_BUDGET_EXCEEDED_PREFIX, _REQUEST_BUDGET_REFUSAL_PREFIX))
    ):
        return reason
    return None

class CandidateCaptureError(RuntimeError):
    """A candidate worktree survived but its diff could not be captured."""

class CandidateWorkspaceTrackingError(RuntimeError):
    """The source worktree changed while a candidate was executing."""

class CandidateAdoptionRecoveryError(RuntimeError):
    """Candidate publication failed and the source still needs recovery."""

def _candidate_worktree_location(lease: Any) -> str:
    """Include an optional location in candidate retention diagnostics."""
    workspace = getattr(lease, "candidate_workspace", None)
    if workspace is None:
        workspace = getattr(lease.environment, "workspace", None)
    return f" at {workspace}" if workspace is not None else ""

class _CandidateLeaseTreeProbe:
    """Expose one candidate lease through the working-tree probe contract."""

    def __init__(self, lease: Any) -> None:
        self._lease = lease

    async def changed(self) -> bool:
        return bool((await self._lease.diff()).strip())

    async def changed_excluding(self, paths: Sequence[str]) -> bool:
        if not paths:
            return await self.changed()
        return bool((await self._lease.diff(exclude_paths=paths)).strip())

    async def diff(self) -> str:
        return await self._lease.diff()

    async def diff_excluding(self, paths: Sequence[str]) -> str:
        return await self._lease.diff(exclude_paths=paths)

def _accepts_environment(method: Any) -> bool:
    try:
        parameters = inspect.signature(method).parameters.values()
    except (TypeError, ValueError):
        return False
    return any(
        parameter.kind is inspect.Parameter.VAR_KEYWORD
        or parameter.name == "environment" and parameter.kind is not inspect.Parameter.POSITIONAL_ONLY
        for parameter in parameters
    )

class _CandidateWorkflowSessionFactory:
    """Bind every child workflow session to one candidate environment."""

    def __init__(self, factory: Any, environment: Any, *, candidate_session_ids: set[int] | None = None) -> None:
        self._factory = factory
        self._environment = environment
        self._candidate_session_ids = candidate_session_ids
        self._isolated_environments: list[tuple[Any, Any]] = []

    def model_request_window(self) -> tuple[float | None, float] | None:
        read = getattr(self._factory, "model_request_window", None)
        return read() if callable(read) else None

    @property
    def environment_revoked(self) -> bool:
        return bool(getattr(self._environment, "revoked", False))

    @property
    def has_pending_isolated_cleanup(self) -> bool:
        return bool(self._isolated_environments)

    @property
    def default_isolation(self):
        return getattr(self._factory, "default_isolation", "shared")

    def resolve_tool_preset(self, name: str) -> Sequence[Any]:
        return self._factory.resolve_tool_preset(name)

    async def acquire_environment(self, *, isolation, label=None, environment=None):
        owner = self._environment if environment is None else environment
        if isolation == "shared":
            return owner
        acquire = getattr(self._factory, "acquire_environment", None)
        if callable(acquire):
            release = getattr(self._factory, "release_isolated_envs", None)
            if not callable(release) or not _accepts_environment(release):
                raise TypeError("candidate isolation requires environment-aware acquisition and scoped release")
            isolated = await acquire(isolation=isolation, label=label, environment=owner)
            self._isolated_environments.append((owner, isolated))
            return isolated
        if isolation == "worktree":
            return await self.acquire_isolated_env(label=label, environment=owner)
        raise ValueError(f"session factory does not support isolation strategy {isolation!r}")

    async def acquire_isolated_env(
        self, *, label: str | None = None, environment: Any | None = None,
    ) -> Any:
        owner = self._environment if environment is None else environment
        acquire = getattr(self._factory, "acquire_isolated_env", None)
        release = getattr(self._factory, "release_isolated_envs", None)
        if not callable(acquire) or not callable(release) or not (
            _accepts_environment(acquire) and _accepts_environment(release)
        ):
            raise TypeError("candidate isolation requires environment-aware acquisition and scoped release")
        isolated = await acquire(label=label, environment=owner)
        self._isolated_environments.append((owner, isolated))
        return isolated

    def build_workflow_session(self, **kwargs: Any) -> Any:
        environment = kwargs.get("env")
        if environment is None:
            environment = self._environment
        session = self._factory.build_workflow_session(**{**kwargs, "env": environment})
        if self._candidate_session_ids is not None:
            # The parent counts usage while the candidate owns cleanup.
            self._candidate_session_ids.add(id(session))
        return session

    async def release_isolated_envs(self, *, environment: Any | None = None) -> None:
        owner = self._environment if environment is None else environment
        if not any(source is owner for source, _isolated in self._isolated_environments):
            return
        release = getattr(self._factory, "release_isolated_envs", None)
        if not callable(release) or not _accepts_environment(release):
            raise TypeError("candidate isolation requires environment-scoped release")
        await release(environment=owner)
        self._isolated_environments = [pair for pair in self._isolated_environments if pair[0] is not owner]

    async def execute_verification(
        self,
        tool: Any,
        params: Mapping[str, object],
        *,
        environment: Any | None = None,
    ) -> str:
        resolved = self._environment if environment is None else environment
        if bool(getattr(resolved, "revoked", False)):
            raise RuntimeError("candidate verification environment is unavailable")
        return await self._factory.execute_verification(tool, params, environment=resolved)

def _verification_evidence(
    tools: list[Any],
) -> tuple[tuple[dict[str, Any], ...], tuple[str, ...]]:
    records: list[dict[str, Any]] = []
    targets: set[str] = set()
    for tool in tools:
        targets.update(str(item) for item in getattr(tool, "verified_targets", ()) if str(item))
        for record in getattr(tool, "verification_records", ()):
            if isinstance(record, dict):
                records.append(dict(record))
    return tuple(records), tuple(sorted(targets))

def _candidate_verification_tools(tools: Sequence[Any]) -> list[Any]:
    """Keep native execution settings and fork candidate-owned observations."""
    scope: dict[object, Any] = {}
    selected = []
    for tool in tools:
        fork = getattr(tool, "fork_verification_scope", None)
        selected.append(fork(scope) if callable(fork) else tool)
    return selected

class WorkflowCandidatesMixin:
    """Runs agent sessions in candidate leases and adopts a selected diff."""

    async def _candidate_source_state(self) -> tuple[str | None, str, str | None]:
        read_revision = getattr(self._candidate_workspace, "source_revision", None)
        revision = await read_revision() if callable(read_revision) else None
        read_index = getattr(self._candidate_workspace, "source_index_revision", None)
        index = await read_index() if callable(read_index) else None
        return revision, await self._candidate_workspace.source_diff(), index

    async def _candidate_source_changed(self, lease: Any, before: tuple[str | None, str, str | None]) -> bool:
        after = await self._candidate_source_state()
        if after[0] != before[0] or after[2] != before[2]:
            return True
        if after[1] != before[1]:
            inspect_contents = getattr(lease, "source_contents_changed", None)
            return bool(await inspect_contents()) if callable(inspect_contents) else True
        inspect_source = getattr(lease, "physical_source_changed", None)
        return bool(await inspect_source()) if callable(inspect_source) else False

    async def _finish_candidate_run(
        self, lease: Any, candidate: CandidateRun | None, failure: BaseException | None,
        *, label: str, preserve_lease: bool, cleanup_quiesced: bool = False,
    ) -> CandidateRun:
        if failure is not None:
            retained = preserve_lease or isinstance(failure, (CandidateCaptureError, CandidateWorkspaceTrackingError))
            cleanup = None
            if not retained:
                cleanup = lease.cleanup
            elif cleanup_quiesced and callable(inspect.getattr_static(lease, "close_execution", None)):
                cleanup = lease.close_execution
            if cleanup is not None:
                try:
                    await await_owned_operation(cleanup())
                except Exception as cleanup_exc:
                    add_exception_note(
                        failure,
                        "candidate cleanup after failure also failed: "
                        f"{type(cleanup_exc).__name__}: {cleanup_exc}"
                    )
            raise failure
        assert candidate is not None
        if preserve_lease:
            return candidate
        try:
            await await_owned_operation(lease.cleanup(), propagate_cancellation=True)
        except Exception as exc:
            detail = f"{type(exc).__name__}: {exc}"
            self._record_agent_failure(f"{label}:cleanup", exc)
            await self.log(f"candidate cleanup failed ({label}): {detail}")
            candidate = replace(
                candidate,
                lifecycle_errors=(*candidate.lifecycle_errors, detail),
            )
        return candidate

    async def _close_candidate_agent_session(self, session: Any, budget_lease: _BudgetLease) -> None:
        errors: list[BaseException] = []
        await close_session_resources((session,), timeout=None, errors=errors)
        enqueue = getattr(session, "enqueue_auto_save", None)
        if callable(enqueue):
            try:
                enqueue()
            except Exception as exc:
                errors.append(exc)
        await _wait_for_candidate_cleanup(budget_lease)
        if errors:
            self._candidate_session_close_failed = True
            detail = "; ".join(f"{type(error).__name__}: {error}" for error in errors)
            raise RuntimeError(f"candidate agent cleanup failed: {detail}") from errors[0]

    async def candidate_agent(
        self,
        prompt: str,
        *,
        label: str,
        tools: Sequence[Any] | None = None,
        budget: int | None = None,
        timeout: float | None = None,
        tool_choice: Any = None,
        thinking: bool | None = None,
        require_isolated_shell: bool = False,
    ) -> CandidateRun:
        """Run a candidate, with Bash restricted to a dedicated sandbox when requested."""
        self._raise_if_environment_revoked()
        if self._candidate_workspace is None:
            raise RuntimeError("candidate workspaces are not available")
        timeout = self._normalize_timeout(timeout)
        budget_lease: _BudgetLease

        async def run_candidate() -> CandidateRun:
            nonlocal budget_lease
            self._raise_if_environment_revoked()
            source_before = await self._candidate_source_state()
            self._raise_if_environment_revoked()
            lease = await self._candidate_workspace.acquire(label)
            token = None
            session = None
            candidate: CandidateRun | None = None
            failure: BaseException | None = None
            preserve_lease = False

            async def wait_owned(owner: Awaitable[Any]) -> None:
                nonlocal failure
                try:
                    await await_owned_operation(owner, propagate_cancellation=True)
                except asyncio.CancelledError as exc:
                    if failure is None:
                        failure = exc

            try:
                self._raise_if_environment_revoked()
                candidate_tools = tools or ()
                if require_isolated_shell and (
                    getattr(lease, "shares_source_execution", False)
                    or not getattr(lease.environment, "process_isolated", False)
                ):
                    candidate_tools = tuple(tool for tool in candidate_tools if tool.name != "bash")
                selected_tools = _candidate_verification_tools(candidate_tools)
                budget_lease = await self._refresh_budget_lease(
                    budget_lease, cap=budget, over_budget_ok=False, label=label,
                )
                token = self._active_budget_lease.set(budget_lease)
                self._raise_if_environment_revoked()
                session = self._factory.build_workflow_session(
                    prompt=prompt,
                    budget=self._capped_session_budget(budget),
                    tools=selected_tools,
                    isolation=False,
                    label=label,
                    tool_choice=tool_choice,
                    thinking=thinking,
                    env=lease.environment,
                )
                self._candidate_owned_session_ids.add(id(session))
                self._track_session(session)
                deadline = self._timeout_deadline(timeout)
                try:
                    output = await self._run_session_turn(
                        session,
                        prompt,
                        deadline=deadline,
                        label=label,
                    )
                except CallerTimeoutError:
                    output = _settled_session_output_before(session, deadline)
                    await self.log(
                        f"candidate agent timed out ({label}) after {timeout}s"
                    )
                except Exception as exc:  # noqa: BLE001 - preserve candidate edits
                    output = None
                    self._record_agent_failure(label, exc)
                    await self.log(f"candidate agent failed ({label}): {exc}")
                await _wait_for_candidate_cleanup(budget_lease)
                try:
                    capture = inspect.getattr_static(lease, "capture_changes", None)
                    diff = await lease.capture_changes() if callable(capture) else await lease.diff()
                except Exception as exc:
                    preserve_lease = True
                    failure = CandidateCaptureError(
                        f"candidate diff capture failed ({label}); "
                        f"worktree preserved{_candidate_worktree_location(lease)}"
                    )
                    failure.__cause__ = exc
                    raise failure
                try:
                    source_changed = await self._candidate_source_changed(lease, source_before)
                except asyncio.CancelledError:
                    preserve_lease = True
                    raise
                except Exception as exc:
                    preserve_lease = True
                    failure = CandidateWorkspaceTrackingError(
                        f"candidate patch was captured, but could not verify source "
                        f"worktree state after candidate {label}; worktree preserved"
                        f"{_candidate_worktree_location(lease)}"
                    )
                    failure.__cause__ = exc
                    raise failure
                if source_changed:
                    preserve_lease = True
                    failure = CandidateWorkspaceTrackingError(
                        f"source worktree changed during candidate {label}. "
                        f"worktree preserved{_candidate_worktree_location(lease)}. "
                        f"original source tree {getattr(lease, 'base_revision', 'unavailable')}"
                    )
                    raise failure
                records, targets = _verification_evidence(selected_tools)
                candidate = CandidateRun(
                    label=label,
                    output=output,
                    diff=diff,
                    test_records=records,
                    verified_targets=targets,
                    source_revision=source_before[0],
                    delivery_diff=getattr(lease, "delivery_diff", None),
                    delivery_paths=getattr(lease, "delivery_paths", ()),
                    delivery_source_diff=diff if getattr(lease, "delivery_diff", None) is not None else None,
                    initial_budget_refusal=_initial_budget_refusal(session),
                )
            except BaseException as exc:
                failure = exc
            finally:
                if token is not None:
                    self._active_budget_lease.reset(token)
                cleanup_task = asyncio.create_task(_wait_for_candidate_cleanup(budget_lease))
                await wait_owned(cleanup_task)
                cleanup_quiesced = not cleanup_task.cancelled() and cleanup_task.exception() is None
            if session is not None:
                recovery_required = preserve_lease
                deferred = False

                async def close_before_release() -> None:
                    try:
                        await self._close_candidate_agent_session(session, budget_lease)
                    finally:
                        if deferred:
                            if not recovery_required:
                                await lease.cleanup()
                            elif callable(inspect.getattr_static(lease, "close_execution", None)):
                                await lease.close_execution()

                close_task = asyncio.create_task(close_before_release())
                try:
                    close_timeout = self._candidate_cleanup_timeout
                    if close_timeout is not None:
                        await wait_owned(asyncio.wait({close_task}, timeout=close_timeout))
                        deferred = not close_task.done()
                    if deferred:
                        preserve_lease = True
                        cleanup_quiesced = False
                        self._deferred_candidate_cleanups.add(close_task)
                        close_task.add_done_callback(consume_task_result)
                        if not isinstance(failure, asyncio.CancelledError):
                            raise TimeoutError("candidate agent cleanup exceeded its deadline")
                    else:
                        await wait_owned(close_task)
                        if close_task.cancelled():
                            raise RuntimeError("candidate agent cleanup was cancelled")
                        close_task.result()
                except Exception as exc:
                    if not deferred:
                        self._deferred_candidate_cleanups.add(close_task)
                    detail = f"{type(exc).__name__}: {exc}"
                    self._record_agent_failure(f"{label}:cleanup", exc)
                    if failure is not None:
                        add_exception_note(failure, detail)
                    elif candidate is not None:
                        candidate = replace(candidate, lifecycle_errors=(*candidate.lifecycle_errors, detail))
                    else:
                        failure = exc
            return await self._finish_candidate_run(
                lease, candidate, failure, label=label, preserve_lease=preserve_lease,
                cleanup_quiesced=cleanup_quiesced,
            )

        async def run() -> CandidateRun:
            nonlocal budget_lease
            permit = self._active_concurrency_permit.get()
            if permit is not None and permit.owner is asyncio.current_task():
                await asyncio.gather(
                    *(asyncio.shield(task) for task in permit.pending_cleanup_tasks if not task.done()),
                    return_exceptions=True,
                )
            # Register with gather siblings before candidate setup takes a session slot.
            budget_lease = await self._acquire_budget_lease(
                budget, over_budget_ok=False, label=label, wait_for_release=True,
            )
            try:
                return await self._run_with_concurrency_permit(run_candidate)
            finally:
                self.budget.release(budget_lease)

        with self._own_workflow_call():
            return await run()

    async def candidate_workflow(
        self,
        workflow_fn: Callable[[Any, dict[str, Any]], Awaitable[Any]],
        args: dict[str, Any],
        *,
        label: str,
        budget: int | None = None,
    ) -> CandidateRun:
        """Run a complete workflow in one isolated candidate worktree."""
        self._raise_if_environment_revoked()
        if self._candidate_workspace is None:
            raise RuntimeError("candidate workspaces are not available")
        if not callable(workflow_fn):
            raise TypeError("candidate workflow must be callable")
        if not isinstance(args, dict):
            raise TypeError("candidate workflow args must be a dict")

        async def run() -> CandidateRun:
            self._raise_if_environment_revoked()
            budget_lease = await self._acquire_budget_lease(
                budget, over_budget_ok=False, label=label, wait_for_release=True,
            )
            try:
                self._raise_if_environment_revoked()
                source_before = await self._candidate_source_state()
                self._raise_if_environment_revoked()
                lease = await self._candidate_workspace.acquire(label)
            except BaseException:
                self.budget.release(budget_lease)
                raise
            child = None
            imports = ExitStack()
            candidate: CandidateRun | None = None
            failure: BaseException | None = None
            preserve_lease = False
            try:
                self._raise_if_environment_revoked()
                budget_lease = await self._refresh_budget_lease(
                    budget_lease, cap=budget, over_budget_ok=False, label=label,
                )
                self._raise_if_environment_revoked()
                workspace = getattr(lease.environment, "workspace", None)
                child = type(self)(
                    _CandidateWorkflowSessionFactory(
                        self._factory,
                        lease.environment,
                        candidate_session_ids=self._candidate_owned_session_ids,
                    ),
                    event_sink=self._event_sink,
                    tracer=self._tracer,
                    max_concurrency=self._max_concurrency,
                    task_concurrency=self._task_concurrency,
                    budget_total=_candidate_budget_total(budget_lease.total, self._limit_mode),
                    limit_mode=self._limit_mode,
                    run_id=self.run_id,
                    tree_probe=_CandidateLeaseTreeProbe(lease),
                    candidate_workspace=None,
                    deadline_monotonic=self._deadline_monotonic,
                    deadline_margin_seconds=self._deadline_margin_seconds,
                    workspace_root=workspace if isinstance(workspace, str) else None,
                )
                # Candidate orchestration consumes no agent slot. Its sessions
                # use the same capacity as every other agent in the run.
                child._semaphore = self._semaphore
                child._task_semaphore = self._task_semaphore
                child._active_task_concurrency_permit = self._active_task_concurrency_permit
                child._budget_escape_state = self._budget_escape_state
                child.budget._parent_allocation = (self.budget, budget_lease)
                child._workflow_imports = imports
                budget_token = self._active_budget_lease.set(budget_lease)
                try:
                    output = await child._run_workflow_body(workflow_fn, dict(args))
                except Exception as exc:  # noqa: BLE001 - preserve candidate edits
                    output = None
                    self._record_agent_failure(label, exc)
                    await self.log(f"candidate workflow failed ({label}): {exc}")
                finally:
                    self._active_budget_lease.reset(budget_token)
                await child.wait_for_pending_cleanup()
                try:
                    capture = inspect.getattr_static(lease, "capture_changes", None)
                    diff = await lease.capture_changes() if callable(capture) else await lease.diff()
                except Exception as exc:
                    preserve_lease = True
                    failure = CandidateCaptureError(
                        f"candidate workflow diff capture failed ({label}); "
                        f"worktree preserved{_candidate_worktree_location(lease)}"
                    )
                    failure.__cause__ = exc
                    raise failure
                try:
                    source_changed = await self._candidate_source_changed(lease, source_before)
                except asyncio.CancelledError:
                    preserve_lease = True
                    raise
                except Exception as exc:
                    preserve_lease = True
                    failure = CandidateWorkspaceTrackingError(
                        f"candidate patch was captured, but could not verify source "
                        f"worktree state after candidate workflow {label}; worktree preserved"
                        f"{_candidate_worktree_location(lease)}"
                    )
                    failure.__cause__ = exc
                    raise failure
                if source_changed:
                    preserve_lease = True
                    failure = CandidateWorkspaceTrackingError(
                        f"source worktree changed during candidate workflow {label}. "
                        f"worktree preserved{_candidate_worktree_location(lease)}. "
                        f"original source tree {getattr(lease, 'base_revision', 'unavailable')}"
                    )
                    raise failure
                candidate = CandidateRun(
                    label=label,
                    output=output,
                    diff=diff,
                    test_records=(),
                    verified_targets=(),
                    source_revision=source_before[0],
                    delivery_diff=getattr(lease, "delivery_diff", None),
                    delivery_paths=getattr(lease, "delivery_paths", ()),
                    delivery_source_diff=diff if getattr(lease, "delivery_diff", None) is not None else None,
                )
            except BaseException as exc:
                failure = exc
            finally:
                cleanup_quiesced = child is None
                deferred = False

                def release_child_scope() -> None:
                    if child is not None:
                        child._workflow_imports = None
                    imports.close()
                    self.budget.release(budget_lease)

                async def wait_owned(owner: Awaitable[Any]) -> None:
                    nonlocal failure
                    try:
                        await await_owned_operation(owner, propagate_cancellation=True)
                    except asyncio.CancelledError as exc:
                        if failure is None:
                            failure = exc

                try:
                    if child is not None:
                        recovery_required = preserve_lease

                        async def finish_child() -> None:
                            errors: list[BaseException] = []
                            try:
                                await child.wait_for_pending_cleanup()
                                await _wait_for_candidate_cleanup(budget_lease)
                                # Closers still own the workspace and imports after execution settles.
                                self.budget.release(budget_lease)
                                sessions = child.sessions
                                closed = await close_session_resources(sessions, timeout=None, errors=errors)
                                await child.wait_for_pending_cleanup()
                                for session in sessions:
                                    enqueue = getattr(session, "enqueue_auto_save", None)
                                    if callable(enqueue):
                                        try:
                                            enqueue()
                                        except Exception as exc:
                                            errors.append(exc)
                                self._candidate_session_close_failed |= not closed or bool(errors)
                                await child.wait_for_pending_cleanup()
                                await _wait_for_candidate_cleanup(budget_lease)
                                try:
                                    await child.release_isolated_workspaces()
                                except Exception as exc:
                                    errors.append(exc)
                                if errors:
                                    detail = "; ".join(f"{type(error).__name__}: {error}" for error in errors)
                                    raise RuntimeError(f"candidate workflow cleanup failed: {detail}") from errors[0]
                            finally:
                                if deferred:
                                    try:
                                        if (
                                            not child.pending_cleanup_tasks
                                            and not child._factory.has_pending_isolated_cleanup
                                        ):
                                            if not recovery_required:
                                                await lease.cleanup()
                                            elif callable(inspect.getattr_static(lease, "close_execution", None)):
                                                await lease.close_execution()
                                    finally:
                                        release_child_scope()

                        try:
                            if isinstance(failure, asyncio.CancelledError):
                                child._agent_run_environment_unsafe = True
                                current = asyncio.current_task()
                                active_calls = child._active_call_tasks.keys() | child._active_collection_calls.keys()
                                for active in active_calls:
                                    if active is not current:
                                        active.cancel()
                            cleanup = asyncio.create_task(finish_child())
                            timeout = self._candidate_cleanup_timeout
                            if timeout is not None:
                                await wait_owned(asyncio.wait({cleanup}, timeout=timeout))
                                deferred = not cleanup.done()
                            if deferred:
                                preserve_lease = True
                                self._deferred_candidate_cleanups.add(cleanup)
                                cleanup.add_done_callback(consume_task_result)
                                # The workflow reports actual cleanup failures when the deferred owner settles.
                                if not isinstance(failure, asyncio.CancelledError):
                                    raise TimeoutError("candidate workflow cleanup exceeded its deadline")
                            else:
                                await wait_owned(cleanup)
                                if cleanup.cancelled():
                                    raise RuntimeError("candidate workflow cleanup was cancelled")
                                cleanup.result()
                                cleanup_quiesced = True
                        except Exception as exc:
                            detail = f"{type(exc).__name__}: {exc}"
                            preserve_lease = preserve_lease or bool(
                                getattr(child._factory, "has_pending_isolated_cleanup", False)
                            )
                            if preserve_lease:
                                detail += f"; candidate worktree retained{_candidate_worktree_location(lease)}"
                            self._record_agent_failure(f"{label}:cleanup", exc)
                            if failure is not None:
                                add_exception_note(failure, detail)
                            elif candidate is not None:
                                candidate = replace(candidate, lifecycle_errors=(*candidate.lifecycle_errors, detail))
                            else:
                                failure = exc
                        finally:
                            for agent_failure in child.agent_failures:
                                self._agent_failures.append({
                                    **agent_failure,
                                    "label": f"{label}/{agent_failure.get('label', 'agent')}"[:240],
                                })
                    if not deferred:
                        pending = [task for task in budget_lease.pending_tasks or () if not task.done()]
                        if pending:
                            await asyncio.gather(*pending, return_exceptions=True)
                    if child is not None:
                        cleanup_quiesced = cleanup_quiesced and not child.pending_cleanup_tasks and not bool(
                            getattr(child._factory, "has_pending_isolated_cleanup", False)
                        )
                finally:
                    if not deferred:
                        release_child_scope()
            return await self._finish_candidate_run(
                lease, candidate, failure, label=label, preserve_lease=preserve_lease,
                cleanup_quiesced=cleanup_quiesced,
            )

        with self._own_workflow_call():
            return await run()

    async def adopt_candidate(
        self,
        candidate: CandidateRun,
        *,
        preserve_paths: Sequence[str] = (),
    ) -> None:
        self._raise_if_environment_revoked()
        if self._candidate_workspace is None:
            raise RuntimeError("candidate workspaces are not available")
        if not isinstance(candidate, CandidateRun):
            raise TypeError("candidate must be a CandidateRun")
        with self._own_workflow_call():
            read_revision = getattr(self._candidate_workspace, "source_revision", None)
            if (
                candidate.source_revision is not None
                and callable(read_revision)
                and await read_revision() != candidate.source_revision
            ):
                raise CandidateWorkspaceTrackingError(
                    f"source worktree changed before candidate adoption {candidate.label}"
                )
            self._raise_if_environment_revoked()
            adopt_run = getattr(self._candidate_workspace, "adopt_run", None)
            if callable(adopt_run):
                # Full-environment backends need the chosen identity even for identical diffs.
                operation = adopt_run(candidate, preserve_paths)
            else:
                operation = self._candidate_workspace.adopt(candidate.diff, preserve_paths)
            await await_owned_operation(operation, propagate_cancellation=True)

__all__ = [
    "CandidateCaptureError",
    "CandidateRun",
    "CandidateWorkspaceTrackingError",
    "WorkflowCandidatesMixin",
]
