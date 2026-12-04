"""Small stateful facade over OpenCollab's shared bootstrap runtimes."""

from __future__ import annotations

import asyncio
import copy
import hashlib
import math
import os
import time
from collections.abc import Mapping, Sequence
from pathlib import Path
from types import MappingProxyType
from typing import Any

from opencollab.application.isolation import isolation_name
from opencollab.application.run_control import RunControl
from opencollab.bootstrap.config import (
    _optional_string,
    build_config,
    resolve_model_route,
    resolve_provider_base_url,
)
from opencollab.bootstrap.environment_profiles import environment_cleanup_timeout
from opencollab.bootstrap.programmatic import (
    ProgrammaticLifecycleError,
    ProgrammaticResult,
    run_agent,
    run_team,
    run_workflow,
)
from opencollab.bootstrap.session_factory import SESSION_MAX_STEPS

from .result import RunError, RunResult


def _positive_int(value: object, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ValueError(f"{name} must be a positive integer")
    return value

def _positive_timeout(value: object, name: str) -> float | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} must be a positive finite number")
    parsed = float(value)
    if not math.isfinite(parsed) or parsed <= 0:
        raise ValueError(f"{name} must be a positive finite number")
    return parsed

def _required_positive_timeout(value: object, name: str) -> float:
    parsed = _positive_timeout(value, name)
    if parsed is None:
        raise ValueError(f"{name} must be a positive finite number")
    return parsed

def _unbounded_limits_requested() -> bool:
    value = os.environ.get("OPENCOLLAB_UNBOUNDED_LIMITS", "").strip().lower()
    if value in {"", "0", "false"}:
        return False
    if value in {"1", "true"}:
        return True
    raise ValueError("OPENCOLLAB_UNBOUNDED_LIMITS must be true or false")

def _non_empty(value: object, name: str) -> str:
    if not isinstance(value, str) or not value.strip() or "\x00" in value:
        raise ValueError(f"{name} must be non-empty text")
    return value

def _optional_run_id(value: object) -> str | None:
    """A caller-chosen run id, written to every file the run leaves."""
    return None if value is None else _non_empty(value, "run_id")

def _path(value: str | os.PathLike[str] | None, name: str) -> Path | None:
    if value is None:
        return None
    parsed = os.fspath(value)
    if not parsed or "\x00" in parsed:
        raise ValueError(f"{name} must be a valid filesystem path")
    return Path(parsed).resolve()

def _public_agent_failure(item: dict[str, Any]) -> dict[str, Any]:
    record = {key: item.get(key) for key in (
        "label", "exception_type", "status_code", "provider_error_type",
    )}
    chain = item.get("exception_chain")
    if isinstance(chain, list):
        nodes = []
        for value in chain[:32]:
            if not isinstance(value, dict) or not all(isinstance(value.get(key), str) for key in ("type", "module")):
                continue
            node = {"type": value["type"][:128], "module": value["module"][:256]}
            node.update({key: value[key] for key in ("errno", "status_code")
                         if isinstance(value.get(key), int) and not isinstance(value[key], bool)})
            nodes.append(node)
        if nodes:
            record["exception_chain"] = nodes
    return record

def _public_result(result: ProgrammaticResult) -> RunResult[Any]:
    agent_failures = tuple(_public_agent_failure(item) for item in result.agent_failures)
    return RunResult(
        output=result.output,
        status=result.status,
        reason=result.reason,
        tokens=result.tokens,
        artifacts=result.artifacts,
        error=result.error,
        metrics=dict(result.metrics),
        agent_failures=agent_failures,
    )

class OpenCollab:
    """Resolve configuration once, then run agents, teams, or workflows."""

    def __init__(
        self,
        workspace: str | os.PathLike[str] = ".",
        *,
        model: str | None = None,
        provider: str | None = None,
        api_key: str | None = None,
        base_url: str | None = None,
        config: Mapping[str, Any] | None = None,
        environment: Any | None = None,
        environment_providers: Mapping[str, Any] | None = None,
        model_routes: Mapping[str, Mapping[str, Any]] | None = None,
    ) -> None:
        raw_workspace = os.fspath(workspace)
        if not raw_workspace or "\x00" in raw_workspace:
            raise ValueError("workspace must be a valid filesystem path")
        resolved_workspace = Path(raw_workspace).resolve()
        if not resolved_workspace.is_dir():
            raise ValueError(f"workspace is not a directory: {resolved_workspace}")
        if config is not None and not isinstance(config, Mapping):
            raise TypeError("config must be a mapping")
        overrides = dict(config or {})
        if model is not None:
            overrides.pop("logical_model", None)
        if model_routes is not None:
            overrides["model_routes"] = dict(model_routes)
        overrides.update(
            {
                key: value
                for key, value in {
                    "model": model,
                    "provider": provider,
                    "api_key": _optional_string(api_key),
                    "base_url": _optional_string(base_url),
                }.items()
                if value is not None
            }
        )
        self._workspace = str(resolved_workspace)
        self._config = build_config(self._workspace, overrides=overrides).model_dump()
        self._config["base_url"] = resolve_provider_base_url(
            self._config["provider"], self._config["base_url"],
        )
        self._environment = environment
        self._environment_providers = dict(environment_providers or {})

    @property
    def configuration(self) -> Mapping[str, Any]:
        """Return read-only non-secret metadata with isolated nested values."""
        effective = resolve_model_route(self._config)
        public_keys = (
            "model",
            "provider",
            "wire_protocol",
            "budget",
            "llm_timeout",
            "temperature",
            "top_p",
            "max_output_tokens",
            "thinking",
            "thinking_params",
            "reasoning_effort",
            "llm_connect_timeout",
            "llm_first_event_timeout",
            "llm_stream_idle_timeout",
            "llm_stream_chat",
            "context_window",
            "llm_max_retries",
            "provider_error_time_budget",
            "request_capacity",
        )
        public = {
            key: copy.deepcopy(effective[key])
            for key in public_keys
            if key in effective
        }
        if effective.get("logical_model") is not None:
            public["logical_model"] = effective["logical_model"]
        if effective.get("model_routes"):
            public["model_routes"] = {
                name: {key: route[key] for key in (
                    "model", "provider", "wire_protocol", "context_window", "request_capacity"
                )}
                for name, route in effective["model_routes"].items()
            }
        base_url = effective.get("base_url")
        public["base_url_sha256"] = (
            hashlib.sha256(base_url.encode("utf-8")).hexdigest()
            if isinstance(base_url, str) and base_url
            else None
        )
        return MappingProxyType(public)

    def create_model_client(self) -> Any:
        """Create a model transport using effective settings; the caller closes it."""
        from opencollab.bootstrap.inspection import configured_model_client

        return configured_model_client(self._config)

    @staticmethod
    def read_session_snapshot(path: str | os.PathLike[str], password: str = "") -> dict[str, Any]:
        """Read a saved session, including completed journal entries, without running it."""
        from opencollab.bootstrap.inspection import read_session_snapshot

        return read_session_snapshot(Path(path), password)

    async def agent(
        self,
        prompt: str,
        *,
        tools: str | Sequence[Any] | None = "coding",
        budget: int | None = None,
        max_steps: int | None = None,
        steps: int | None = None,
        timeout: float | None = None,
        cleanup_timeout: float = 2.0,
        artifacts: str | os.PathLike[str] | None = None,
        trace: bool = True,
        name: str = "agent",
        system_prompt: str | None = None,
        llm: Any | None = None,
        profile: str | None = None,
        run_id: str | None = None,
        run_control: RunControl | None = None,
    ) -> RunResult[str]:
        """Run a single agent using Base or an explicitly named profile.

        Base currently selects Single2. Explicit tools and system prompts
        customize the selected implementation for this run.
        """
        started_at = time.monotonic()
        _non_empty(prompt, "prompt")
        _optional_run_id(run_id)
        if run_control is not None and not isinstance(run_control, RunControl):
            raise TypeError("run_control must be a RunControl or None")
        from opencollab.bootstrap.agent_profiles import resolve_agent_profile

        agent_profile = resolve_agent_profile(profile)
        _non_empty(name, "name")
        if system_prompt is not None:
            _non_empty(system_prompt, "system_prompt")
        if not isinstance(trace, bool):
            raise ValueError("trace must be a boolean")
        if max_steps is not None and steps is not None:
            raise ValueError("max_steps and steps cannot both be set")
        unbounded_limits = _unbounded_limits_requested()
        explicit_budget = budget is not None
        explicit_steps = max_steps is not None or steps is not None
        resolved_budget = _positive_int(
            self._config["budget"] if budget is None else budget,
            "budget",
        )
        resolved_max_steps = (
            agent_profile.default_steps
            if max_steps is None and steps is None
            else _positive_int(
                max_steps if max_steps is not None else steps,
                "max_steps" if max_steps is not None else "steps",
            )
        )
        try:
            result = await run_agent(
                prompt=prompt,
                config=self._config,
                workspace=self._workspace,
                tools=tools,
                max_tokens=(
                    None
                    if unbounded_limits
                    and not (
                        agent_profile.honor_explicit_limits
                        and explicit_budget
                    )
                    else resolved_budget
                ),
                max_steps=(
                    None
                    if unbounded_limits
                    and not (
                        agent_profile.honor_explicit_limits
                        and explicit_steps
                    )
                    else resolved_max_steps
                ),
                timeout=_positive_timeout(timeout, "timeout"),
                cleanup_timeout=_required_positive_timeout(
                    cleanup_timeout,
                    "cleanup_timeout",
                ),
                artifacts=_path(artifacts, "artifacts"),
                trace=trace,
                environment=self._environment,
                name=name,
                system_prompt=system_prompt or agent_profile.system_prompt,
                llm=llm,
                agent_profile=agent_profile,
                run_id=run_id,
                run_control=run_control,
                started_at=started_at,
            )
        except ProgrammaticLifecycleError as exc:
            raise RunError(str(exc)) from exc
        return _public_result(result)

    async def agent2(self, prompt: str, **kwargs: Any) -> RunResult[str]:
        """Run the isolated OC Single2 standalone-agent profile."""
        if "profile" in kwargs:
            raise ValueError(
                "agent2 selects profile='single2'; use agent to select another profile"
            )
        kwargs.setdefault("name", "single2")
        return await self.agent(prompt, profile="single2", **kwargs)

    async def team(
        self,
        prompt: str,
        *,
        config: str | os.PathLike[str] | None = None,
        budget: int | None = None,
        timeout: float | None = None,
        cleanup_timeout: float | None = None,
        artifacts: str | os.PathLike[str] | None = None,
        trace: bool = True,
        use_worktrees: bool = True,
        isolation: str | None = None,
        prebuild_team: bool = False,
        allow_unisolated_shell: bool | None = None,
        max_steps: int | None = SESSION_MAX_STEPS,
        serialize_turns: bool = False,
        record_delivery_tree: bool = False,
        run_id: str | None = None,
    ) -> RunResult[str]:
        """Run one scheduler-controlled team turn.

        ``prebuild_team`` seats all declared roles before the first model call and
        refuses later spawns. ``max_steps`` applies the same ceiling to every seat.
        A client-supplied environment hosts agent 0 and isolated teammate views when
        ``use_worktrees`` is enabled.

        ``allow_unisolated_shell`` permits unsandboxed commands for initial seats. None
        leaves that permission off for SDK runs. SDK agents have no ask-user tool.

        ``serialize_turns`` runs one seat at a time while retaining all communication
        edges. A parent waiting for spawn_with_review yields to its children before
        resuming. The setting is recorded under assigned.topology_nodes.

        ``budget`` supplies the shared token pool. Per-role ``budget.tokens`` in a
        team configuration instead defines independent allowances and their total.
        Combining those allowances with an explicit budget raises ValueError.

        ``timeout`` covers workspace preparation and the team turn. Cleanup has
        its own ``cleanup_timeout``.

        ``record_delivery_tree`` adds ``metrics["tree_snapshots"]`` for agent 0's
        tree before turns and at accepted messages. Serialized boundaries support
        seat attribution. It defaults to False, omitting the metric and probe cost.
        Both prebuild_team and serialize_turns also default to False.
        """
        _non_empty(prompt, "prompt")
        _optional_run_id(run_id)
        if not isinstance(trace, bool) or not isinstance(use_worktrees, bool):
            raise ValueError("trace and use_worktrees must be booleans")
        if not isinstance(prebuild_team, bool):
            raise ValueError("prebuild_team must be a boolean")
        if not isinstance(serialize_turns, bool):
            raise ValueError("serialize_turns must be a boolean")
        if not isinstance(record_delivery_tree, bool):
            raise ValueError("record_delivery_tree must be a boolean")
        if allow_unisolated_shell is not None and not isinstance(allow_unisolated_shell, bool):
            raise ValueError("allow_unisolated_shell must be a boolean or None")
        resolved_team_max_steps = None if max_steps is None else _positive_int(max_steps, "max_steps")
        team_path = _path(config, "config")
        try:
            result = await run_team(
                prompt=prompt,
                config=self._config,
                workspace=self._workspace,
                team_config_path=team_path,
                max_tokens=_positive_int(
                    self._config["budget"] if budget is None else budget,
                    "budget",
                ),
                timeout=_positive_timeout(timeout, "timeout"),
                cleanup_timeout=(None if cleanup_timeout is None else
                                 _required_positive_timeout(cleanup_timeout, "cleanup_timeout")),
                artifacts=_path(artifacts, "artifacts"),
                trace=trace,
                use_worktrees=use_worktrees,
                **({"isolation": isolation_name(isolation),
                    "environment_providers": self._environment_providers}
                   if isolation is not None or self._environment_providers else {}),
                prebuild_team=prebuild_team,
                allow_unisolated_shell=allow_unisolated_shell,
                max_steps=resolved_team_max_steps,
                serialize_turns=serialize_turns,
                environment=self._environment,
                record_delivery_tree=record_delivery_tree,
                budget_explicit=budget is not None,
                run_id=run_id,
            )
        except ProgrammaticLifecycleError as exc:
            raise RunError(str(exc)) from exc
        return _public_result(result)

    async def workflow(
        self,
        flow: Any,
        inputs: Mapping[str, Any] | None = None,
        *,
        budget: int | None = None,
        concurrency: int = 4,
        task_concurrency: int | None = None,
        timeout: float | None = None,
        max_steps: int | None = 100,
        system_prompt: str | None = None,
        agent_profile: str | None = None,
        cleanup_timeout: float | None = None,
        artifacts: str | os.PathLike[str] | None = None,
        trace: bool = True,
        candidate_workspace: Any | None = None,
        run_id: str | None = None,
        llm: Any | None = None,
        limit_mode: str = "environment",
        isolation: str | None = None,
    ) -> RunResult[Any]:
        """Run a workflow name, decorated function, or plain async function.

        Names resolve installed built-ins and caller-authored modules from the
        workspace's ``workflows/`` directory or ``OPENCOLLAB_WORKFLOWS_DIR``.
        A caller module using an installed name raises a duplicate-name error.

        ``concurrency`` limits agent sessions. ``task_concurrency`` separately
        limits active parallel/pipeline units across the workflow, including
        candidate child workflows, and defaults to ``concurrency``. Mixed agent
        and task work may therefore peak at the sum of both limits.

        ``agent_profile`` selects the shared agent configuration for every
        workflow role while preserving each role's explicit tool permissions.
        Omitting it retains each role's own configuration. Explicit Base,
        default, or single selects the default single-agent implementation.

        ``candidate_workspace`` injects an existing candidate workspace port,
        for environments whose result is more than a repository patch.
        """
        started_at = asyncio.get_running_loop().time()
        _optional_run_id(run_id)
        from opencollab.bootstrap.agent_profiles import resolve_agent_profile

        resolved_agent_profile = (
            None if agent_profile is None else resolve_agent_profile(agent_profile)
        )
        if isinstance(flow, str):
            from opencollab.bootstrap.workflow_runtime import discover_workflows

            name = _non_empty(flow, "flow")
            directory = os.environ.get("OPENCOLLAB_WORKFLOWS_DIR", "workflows")
            if not os.path.isabs(directory):
                directory = os.path.join(self._workspace, directory)
            registry = discover_workflows(directory, include_builtin=True)
            try:
                flow = registry.get(name)
            except KeyError:
                available = ", ".join(spec.name for spec in registry.list_specs())
                raise ValueError(f"unknown workflow {name!r}. Available workflows {available}") from None
        if not callable(flow) and not callable(getattr(flow, "fn", None)):
            raise TypeError("flow must be a workflow name, function, or spec")
        if inputs is not None and not isinstance(inputs, Mapping):
            raise TypeError("inputs must be a mapping")
        normalized_inputs = dict(inputs or {})
        if any(not isinstance(key, str) for key in normalized_inputs):
            raise ValueError("workflow input keys must be strings")
        if system_prompt is not None:
            _non_empty(system_prompt, "system_prompt")
        if not isinstance(trace, bool):
            raise ValueError("trace must be a boolean")
        if limit_mode not in {"environment", "explicit"}:
            raise ValueError("limit_mode must be environment or explicit")
        unbounded_limits = limit_mode == "environment" and _unbounded_limits_requested()
        resolved_budget = (
            None
            if unbounded_limits
            else _positive_int(
                self._config["budget"] if budget is None else budget,
                "budget",
            )
        )
        resolved_max_steps = (
            None
            if unbounded_limits or max_steps is None
            else _positive_int(max_steps, "max_steps")
        )
        try:
            result = await run_workflow(
                workflow=flow,
                inputs=normalized_inputs,
                config=self._config,
                workspace=self._workspace,
                max_tokens=resolved_budget,
                max_concurrency=_positive_int(concurrency, "concurrency"),
                task_concurrency=(
                    None
                    if task_concurrency is None
                    else _positive_int(task_concurrency, "task_concurrency")
                ),
                timeout=_positive_timeout(timeout, "timeout"),
                started_at=started_at,
                max_steps=resolved_max_steps,
                system_prompt=system_prompt,
                agent_profile=resolved_agent_profile,
                llm=llm,
                limit_mode=limit_mode,
                **({"isolation": isolation_name(isolation),
                    "environment_providers": self._environment_providers}
                   if isolation is not None or self._environment_providers else {}),
                cleanup_timeout=_required_positive_timeout(
                    environment_cleanup_timeout(self._config, cleanup_timeout, default=2.0),
                    "cleanup_timeout",
                ),
                artifacts=_path(artifacts, "artifacts"),
                trace=trace,
                environment=self._environment,
                candidate_workspace=candidate_workspace,
                run_id=run_id,
            )
        except ProgrammaticLifecycleError as exc:
            raise RunError(str(exc)) from exc
        return _public_result(result)

__all__ = ["OpenCollab"]
