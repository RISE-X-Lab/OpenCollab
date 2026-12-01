"""Workflow session construction and application-context wiring."""

from __future__ import annotations

import contextvars
import os
from collections.abc import Callable, Mapping, Sequence
from typing import Any

from opencollab.adapters.candidate_workspace import EnvCandidateWorkspace
from opencollab.adapters.docker_candidate_workspace import DockerCandidateWorkspace, supports_docker_candidate_leases
from opencollab.adapters.env import LocalEnvironment
from opencollab.adapters.llm.providers import RESPONSES
from opencollab.adapters.llm.retry import RetryTimeBudget
from opencollab.adapters.llm.types import (
    DEFAULT_MAX_OUTPUT_TOKENS,
    model_capabilities,
)
from opencollab.adapters.session_environments import SessionEnvironmentPool
from opencollab.adapters.working_tree import MAX_WORKING_TREE_DIFF_CHARS, EnvWorkingTreeProbe
from opencollab.adapters.worktree_pool import WorktreePool
from opencollab.application.isolation import isolation_name
from opencollab.application.ports import EventPublisherPort, TracePort
from opencollab.application.tool_execution_runtime import ToolRuntime
from opencollab.application.workflow import WorkflowContext
from opencollab.application.workflow_budget import _positive_concurrency
from opencollab.application.workflow_registry import WorkflowSpec
from opencollab.bootstrap._workflow_runtime_state import WORKFLOW_AGENT_PROMPT
from opencollab.bootstrap.agent_profiles import SingleAgentProfile
from opencollab.bootstrap.config import (
    DEFAULT_TEMPERATURE,
    DEFAULT_THINKING,
    DEFAULT_TOP_P,
    resolve_model_route,
    resolve_thinking_params,
)
from opencollab.bootstrap.environment_profiles import configured_environment_providers
from opencollab.bootstrap.session_factory import (
    build_session,
    validate_responses_model_controls,
    workflow_transcript_path,
)
from opencollab.domain.agent import Agent

_WORKFLOW_ENV_OVERRIDE: contextvars.ContextVar[Any | None] = contextvars.ContextVar(
    "workflow_environment_override",
    default=None,
)

class _CandidateSourceTreeProbe:
    """Read source evidence through the supplied candidate workspace port."""

    def __init__(self, workspace: Any, *, max_diff_chars: int | None = None) -> None:
        self._workspace = workspace
        self._max_diff_chars = max_diff_chars

    async def diff(self) -> str:
        diff = await self._workspace.source_diff()
        if self._max_diff_chars is not None and len(diff) > self._max_diff_chars:
            raise RuntimeError("working-tree diff exceeded aggregate evidence limit")
        return diff

    async def changed(self) -> bool:
        if isinstance(self._workspace, EnvCandidateWorkspace):
            return await self._workspace._source_changed()
        return bool(await self._workspace.source_diff())

    async def changed_excluding(self, paths: Sequence[str]) -> bool:
        if isinstance(self._workspace, EnvCandidateWorkspace):
            return await self._workspace._source_changed(paths)
        return bool(await self._workspace.source_diff(paths))

class WorkflowSessionFactory:
    """``WorkflowSessionFactoryPort`` bound to the concrete ``build_session``.

    Each ``build_workflow_session`` call assembles a fresh one-shot ``Agent``
    (carrying the resolved LLM config) and a self-wiring ``Session``. ``tools``
    from the caller become the agent's toolset. ``isolation=True`` is served by
    ``acquire_isolated_env``, which lends the session a worktree of its own from
    the same pool the scheduler uses for teammates.
    """

    def __init__(
        self,
        *,
        model: str,
        provider: str,
        wire_protocol: str = "chat_completions",
        api_key: str | None,
        auth_token: str | None = None,
        base_url: str | None,
        workspace: str | None = None,
        tracer: TracePort | None = None,
        event_sink: EventPublisherPort | None = None,
        llm_timeout: float | None = 600.0,
        max_steps: int | None = None,
        system_prompt: str = WORKFLOW_AGENT_PROMPT,
        agent_profile: SingleAgentProfile | None = None,
        temperature: float = DEFAULT_TEMPERATURE,
        top_p: float | None = DEFAULT_TOP_P,
        max_output_tokens: int = DEFAULT_MAX_OUTPUT_TOKENS,
        context_window: int | None = None,
        thinking: bool = DEFAULT_THINKING,
        thinking_params: dict | None = None,
        thinking_params_explicit: bool | None = None,
        reasoning_effort: str | None = None,
        llm_max_retries: int = 3,
        llm_connect_timeout: float = 30.0,
        llm_first_event_timeout: float | None = 180.0,
        llm_stream_idle_timeout: float | None = 180.0,
        provider_error_time_budget: float = 0.0,
        save_dir: str | None = None,
        env: Any | None = None,
        llm_stream_chat: bool = False,
        llm: Any | None = None,
        session_builder: Callable[..., Any] | None = None,
        run_id: str | None = None,
        isolation: str | None = None,
        environment_providers: Any | None = None,
        model_routes: dict[str, Any] | None = None,
        logical_model: str | None = None,
        request_pool: str | None = None,
        request_capacity: int | None = None,
    ) -> None:
        self._llm = llm
        self._session_builder = session_builder
        self._run_id = run_id
        self.default_isolation = isolation_name(isolation, default="shared")
        self._environment_providers = environment_providers
        self._strategy_pool = None
        self._strategy_envs = []
        settings = resolve_model_route({
            "model": model, "provider": provider, "wire_protocol": wire_protocol,
            "api_key": api_key, "auth_token": auth_token, "base_url": base_url,
            "context_window": context_window, "model_routes": model_routes or {}, "logical_model": logical_model,
            "request_pool": request_pool, "request_capacity": request_capacity,
        })
        model, provider, wire_protocol = (settings[key] for key in ("model", "provider", "wire_protocol"))
        api_key, auth_token, base_url = (settings[key] for key in ("api_key", "auth_token", "base_url"))
        context_window = settings["context_window"]
        self._logical_model = settings.get("logical_model")
        self._request_pool = settings.get("request_pool")
        self._request_capacity = settings.get("request_capacity")
        self._model = model
        self._provider = provider
        self._wire_protocol = wire_protocol
        self._api_key = api_key
        self._auth_token = auth_token
        self._base_url = base_url
        self._workspace = workspace
        self._tracer = tracer
        self._event_sink = event_sink
        self._llm_timeout = llm_timeout
        self._max_steps = max_steps
        self._system_prompt = system_prompt
        self._agent_profile = agent_profile
        self._temperature = temperature
        self._top_p = top_p
        self._max_output_tokens = max_output_tokens
        self._context_window = context_window
        self._thinking = thinking
        self._thinking_params = resolve_thinking_params(thinking_params)
        self._thinking_params_explicit = (
            thinking_params is not None if thinking_params_explicit is None else thinking_params_explicit
        )
        self._reasoning_effort = reasoning_effort
        self._llm_max_retries = llm_max_retries
        self._llm_connect_timeout = llm_connect_timeout
        self._llm_first_event_timeout = llm_first_event_timeout
        self._llm_stream_idle_timeout = llm_stream_idle_timeout
        self._llm_stream_chat = llm_stream_chat
        self._provider_error_time_budget = provider_error_time_budget
        self._provider_retry_budget = (
            RetryTimeBudget(provider_error_time_budget)
            if provider_error_time_budget > 0
            else None
        )
        # Each session autosaves to ``<seq>_<role>.json`` under this run folder.
        # ``None`` keeps sessions ephemeral.
        self._save_dir = save_dir
        self._env = env
        self._session_seq = 0
        # Create the shared WorktreePool on the first isolated session so workflow
        # agents and teammates use the same workspace and handoff semantics.
        self._worktree_pool: WorktreePool | None = None
        self._candidate_isolation_leases: list[tuple[Any, Any]] = []
        self._owned_source_environment: LocalEnvironment | None = None
        self._owned_docker_candidate_workspace: DockerCandidateWorkspace | None = None

    def model_request_window(self) -> tuple[float | None, float]:
        return self._llm_timeout, self._provider_error_time_budget

    @property
    def environment_revoked(self) -> bool:
        return self._env is not None and bool(getattr(self._env, "revoked", False))

    def _next_aid(self) -> int:
        """Allocate this session's agent id.

        One integer per session, handed to ``build_session`` as ``aid`` and
        reused as the transcript's ``seq`` prefix so a run folder's filenames
        and its trace records name the same agent. Allocation happens on every
        build, not only when a run folder is configured: without it every
        workflow agent would keep ``build_session``'s ``aid=-1`` default and a
        ``tool_exec`` record could not be traced back to the agent that ran it.

        Incrementing has no ``await`` so it is atomic under the event loop's
        cooperative scheduling even when ``parallel``/``pipeline`` build many
        sessions concurrently.
        """
        aid = self._session_seq
        self._session_seq += 1
        return aid

    def _save_path(self, aid: int, label: str | None) -> str | None:
        """Per-session transcript path: ``<save_dir>/<aid>_<role>.json``.

        Returns ``None`` when no run folder is configured. The caller's
        ``label`` (e.g. ``coder:s1r2``) is slugged into the name so a run folder
        reads as its workflow phases at a glance.
        """
        if self._save_dir is None:
            return None
        return workflow_transcript_path(self._save_dir, aid, label)

    async def acquire_environment(self, *, isolation: str, label=None, environment=None):
        if isolation == "shared":
            return environment
        if isolation == "worktree" and not self._environment_providers:
            if environment is None:
                return await self.acquire_isolated_env(label=label)
            return await self.acquire_isolated_env(label=label, environment=environment)
        if self._strategy_pool is None:
            self._strategy_pool = SessionEnvironmentPool(
                self._workspace or ".", isolation=self.default_isolation,
                base_environment=self._env, providers=self._environment_providers,
                owned_save_dir=self._save_dir,
            )
        env = await self._strategy_pool.acquire(label or "workflow-agent", source=environment, isolation=isolation)
        self._strategy_envs.append((environment, env))
        return env

    async def acquire_isolated_env(
        self, *, label: str | None = None, environment: Any | None = None
    ) -> Any:
        """Check out a working tree this agent alone edits.

        A linked worktree, so it shares ``.git/objects`` with the workspace it
        came from: a commit made in here is reachable from every other agent's
        tree the moment it exists, which is what lets one agent hand its work to
        another by naming a sha instead of by leaving files where the other one
        will find them.

        ``label`` names the branch, so a leftover tree says which agent made it.
        The supplied environment owns the source repository. Without one, the
        explicit workspace or current directory is copied or checked out into
        a private worktree; an isolation request never shares the source tree.
        """
        if environment is not None:
            workspace = EnvCandidateWorkspace(environment)
            lease = await workspace.acquire(label or "workflow-agent")
            self._candidate_isolation_leases.append((environment, lease))
            return lease.environment
        if self._worktree_pool is None:
            self._worktree_pool = WorktreePool(
                self._workspace or ".",
                use_worktrees=True,
                base_environment=self._env,
                owned_save_dir=self._save_dir,
            )
        return await self._worktree_pool.acquire(label or "workflow-agent")

    async def release_isolated_envs(self, *, environment: Any | None = None) -> None:
        """Release each owned environment and retain failed leases for retry."""
        errors: list[Exception] = []
        if self._strategy_pool is not None:
            if environment is None:
                try:
                    await self._strategy_pool.release()
                except Exception as exc:
                    errors.append(exc)
                else:
                    self._strategy_pool = None
                    self._strategy_envs.clear()
            else:
                for owner, env in tuple(self._strategy_envs):
                    if owner is not environment:
                        continue
                    try:
                        await self._strategy_pool.release_env(env)
                    except Exception as exc:
                        errors.append(exc)
                    else:
                        self._strategy_envs.remove((owner, env))
        for owner, lease in tuple(self._candidate_isolation_leases):
            if environment is not None and owner is not environment:
                continue
            try:
                await lease.cleanup()
            except Exception as exc:
                errors.append(exc)
            else:
                self._candidate_isolation_leases.remove((owner, lease))
        if environment is None and self._worktree_pool is not None:
            try:
                await self._worktree_pool.release()
            except Exception as exc:
                errors.append(exc)
        if environment is None and self._owned_docker_candidate_workspace is not None:
            try:
                await self._owned_docker_candidate_workspace.retry_cleanup()
            except Exception as exc:
                errors.append(exc)
            else:
                self._owned_docker_candidate_workspace = None
        # Keep the source usable until all candidate and isolated workspace
        # owners have finished. Borrowed environments stay with their caller.
        if environment is None and not errors and self._owned_source_environment is not None:
            try:
                await self._owned_source_environment.cleanup()
            except Exception as exc:
                errors.append(exc)
            else:
                self._owned_source_environment = None
        if errors:
            detail = "; ".join(f"{type(error).__name__}: {error}" for error in errors)
            raise OSError(f"isolated environment cleanup failed: {detail}") from errors[0]

    def resolve_tool_preset(self, name: str) -> Sequence[Any]:
        if self._agent_profile is not None:
            return self._agent_profile.resolve_tools(name)
        from opencollab.bootstrap.programmatic import resolve_tools

        return resolve_tools(name)

    def build_workflow_session(
        self,
        *,
        prompt: str,
        budget: int | None,
        tools: str | Sequence[Any] | None = None,
        isolation: bool = False,
        label: str | None = None,
        tool_choice: Any = None,
        thinking: bool | None = None,
        env: Any | None = None,
        system_prompt: str | None = None,
        max_steps: int | None = None,
        run_control: Any | None = None,
    ) -> Any:
        use_thinking = self._thinking if thinking is None else thinking
        use_reasoning_effort = None if thinking is False else self._reasoning_effort
        reasoning_effort_policy = "suppressed" if thinking is False else "configured"
        capabilities = model_capabilities(self._model)
        if self._thinking and not capabilities.honors_workflow_thinking_override:
            use_thinking = True
            use_reasoning_effort = self._reasoning_effort
            reasoning_effort_policy = "configured"
        # An isolated agent brings its own tree; everyone else shares the run's.
        session_env = env if env is not None else self._env
        if session_env is None:
            session_env = (
                LocalEnvironment(self._workspace)
                if self._workspace
                else LocalEnvironment()
            )
        explicit_prompt = system_prompt is not None
        system_prompt = self._system_prompt if system_prompt is None else system_prompt
        environment_workspace = getattr(session_env, "workspace", None)
        if (
            not explicit_prompt and isinstance(self._workspace, str) and self._workspace
            and isinstance(environment_workspace, str) and environment_workspace
            and environment_workspace != self._workspace
        ):
            system_prompt = system_prompt.replace(self._workspace, environment_workspace)
        # The workflow owns role permissions and verification-tool instances.
        # Profile resolution keeps explicit tools, including evidence wrappers.
        if isinstance(tools, str):
            resolved_tools = list(self.resolve_tool_preset(tools))
        else:
            resolved_tools = list(
                (tools or []) if self._agent_profile is None else self._agent_profile.resolve_tools(tools)
            )
        if self._agent_profile is not None and not explicit_prompt:
            system_prompt = self._profile_prompt(system_prompt, resolved_tools, label)
        if self._wire_protocol == RESPONSES:
            validate_responses_model_controls(
                self._model,
                role_name="workflow_agent",
                tools_present=bool(resolved_tools),
                top_p=self._top_p,
                reasoning_effort=use_reasoning_effort,
            )
        agent = Agent(
            name="workflow_agent",
            system_prompt=system_prompt,
            tools=resolved_tools,
            model=self._model,
            provider=self._provider,
            wire_protocol=self._wire_protocol,
            api_key=self._api_key,
            auth_token=self._auth_token,
            base_url=self._base_url,
            logical_model=self._logical_model,
            request_pool=self._request_pool,
            request_capacity=self._request_capacity,
            temperature=self._temperature,
            top_p=self._top_p,
            max_tokens_per_step=self._max_output_tokens,
            context_window=self._context_window,
            thinking=use_thinking,
            thinking_params=self._thinking_params,
            thinking_params_explicit=self._thinking_params_explicit,
            reasoning_effort=use_reasoning_effort,
            reasoning_effort_policy=reasoning_effort_policy,
            llm_max_retries=self._llm_max_retries,
            llm_connect_timeout=self._llm_connect_timeout,
            llm_first_event_timeout=self._llm_first_event_timeout,
            llm_stream_idle_timeout=self._llm_stream_idle_timeout,
            llm_stream_chat=self._llm_stream_chat,
            provider_error_time_budget=self._provider_error_time_budget,
            tool_choice=tool_choice,
        )
        aid = self._next_aid()
        return (self._session_builder or build_session)(
            agent=agent,
            env=session_env,
            tracer=self._tracer,
            max_budget_tokens=budget,
            max_steps=self._max_steps if max_steps is None else max_steps,
            event_sink=self._event_sink,
            llm_timeout=self._llm_timeout,
            provider_retry_budget=self._provider_retry_budget,
            aid=aid,
            auto_save_path=self._save_path(aid, label),
            agent_profile=self._agent_profile,
            **({"llm": self._llm} if self._llm is not None else {}),
            **({"run_control": run_control} if run_control is not None else {}),
            **({"run_id": self._run_id} if self._run_id is not None else {}),
        )

    def _profile_prompt(
        self,
        workflow_prompt: str,
        tools: Sequence[Any],
        label: str | None,
    ) -> str:
        profile = self._agent_profile
        assert profile is not None
        names = [str(tool.name) for tool in tools]
        available = ", ".join(f"`{name}`" for name in names) or "none"
        role = label or "workflow agent"
        permissions = (
            "\n\n## Workflow role and permissions\n\n"
            f"The current role is {role!r}. Its available tools are {available}. "
            "This exact tool list governs the session. Follow the role duties in "
            "the workflow context and user task. They take precedence over the "
            "general software-repair duties and submission steps above. "
            "Use the provided tool interface for this role's allowed operations."
        )
        capture_names = [
            name for name in names if name in {"structured_output", "submit_findings"}
        ]
        if capture_names:
            permissions += (
                " Complete this role by calling "
                + " or ".join(f"`{name}`" for name in capture_names)
                + " with a valid payload matching its schema. This structured "
                "submission requirement takes precedence over the ordinary-text "
                "final response described above."
            )
        return (
            profile.system_prompt
            + "\n\n## Workflow context\n\n"
            + workflow_prompt
            + permissions
        )

    async def execute_verification(
        self,
        tool: Any,
        params: Mapping[str, object],
        *,
        environment: Any | None = None,
    ) -> str:
        """Execute a verification tool without creating an agent session."""
        resolved_environment = environment if environment is not None else self._env
        owned_environment = False
        if resolved_environment is None:
            resolved_environment = (
                LocalEnvironment(self._workspace)
                if self._workspace
                else LocalEnvironment()
            )
            owned_environment = True
        if bool(getattr(resolved_environment, "revoked", False)):
            raise RuntimeError("verification environment is unavailable")
        if owned_environment:
            await resolved_environment.setup()
        try:
            result = await tool.execute_with_runtime(
                dict(params),
                ToolRuntime(
                    environment=resolved_environment,
                    safety_policy=None,
                    permission_policy=None,
                ),
            )
            if not isinstance(result, str):
                raise TypeError("verification tool must return text")
            return result
        finally:
            if owned_environment:
                await resolved_environment.cleanup()

def build_workflow_context(
    *,
    cfg: dict[str, Any],
    workspace: str | None = None,
    tracer: TracePort | None = None,
    event_sink: EventPublisherPort | None = None,
    budget: int | None = None,
    max_concurrency: int = 4,
    task_concurrency: int | None = None,
    max_steps: int | None = None,
    system_prompt: str = WORKFLOW_AGENT_PROMPT,
    agent_profile: SingleAgentProfile | None = None,
    save_dir: str | None = None,
    env: Any | None = None,
    source_root: str | None = None,
    deadline_monotonic: float | None = None,
    deadline_margin_seconds: float = 120.0,
    candidate_workspace: Any | None = None,
    llm: Any | None = None,
    session_builder: Callable[..., Any] | None = None,
    limit_mode: str = "environment",
    isolation: str | None = None,
    environment_providers: Any | None = None,
    run_id: str | None = None,
) -> WorkflowContext:
    """Build a :class:`WorkflowContext` wired to the concrete session factory.

    ``cfg`` is the resolved config dict (``model`` / ``provider`` / ``api_key`` /
    ``base_url`` / ``budget`` / optional ``llm_timeout`` / ``temperature``)
    produced by the CLI's
    file-first config resolution — so a stale shell ``ANTHROPIC_API_KEY`` cannot
    shadow the configured key. ``budget`` overrides ``cfg['budget']`` when given;
    ``None`` for an unbounded workflow. ``save_dir``, when given, is the run
    folder each session's transcript is autosaved into; ``None`` keeps sessions
    ephemeral.
    """
    environment = env if env is not None else _WORKFLOW_ENV_OVERRIDE.get()
    environment_providers = configured_environment_providers(cfg, environment_providers, isolation=isolation)
    factory = WorkflowSessionFactory(
        llm=llm,
        session_builder=session_builder,
        run_id=run_id,
        isolation=isolation, environment_providers=environment_providers,
        model=cfg["model"],
        provider=cfg["provider"],
        model_routes=cfg.get("model_routes"),
        logical_model=cfg.get("logical_model"),
        request_pool=cfg.get("request_pool"),
        request_capacity=cfg.get("request_capacity"),
        wire_protocol=cfg.get("wire_protocol", "chat_completions"),
        api_key=cfg.get("api_key"),
        auth_token=cfg.get("auth_token"),
        base_url=cfg.get("base_url"),
        workspace=workspace,
        tracer=tracer,
        event_sink=event_sink,
        llm_timeout=float(cfg.get("llm_timeout", 600.0)),
        max_steps=max_steps,
        system_prompt=system_prompt,
        agent_profile=agent_profile,
        temperature=float(cfg.get("temperature", DEFAULT_TEMPERATURE)),
        top_p=cfg.get("top_p", DEFAULT_TOP_P),
        max_output_tokens=int(cfg.get("max_output_tokens", DEFAULT_MAX_OUTPUT_TOKENS)),
        context_window=cfg.get("context_window"),
        thinking=bool(cfg.get("thinking", DEFAULT_THINKING)),
        thinking_params=resolve_thinking_params(cfg.get("thinking_params")),
        thinking_params_explicit=cfg.get("thinking_params_explicit", cfg.get("thinking_params") is not None),
        reasoning_effort=cfg.get("reasoning_effort"),
        llm_max_retries=int(cfg.get("llm_max_retries", 3)),
        llm_connect_timeout=float(cfg.get("llm_connect_timeout", 30.0)),
        llm_first_event_timeout=float(cfg.get("llm_first_event_timeout", 180.0)),
        llm_stream_idle_timeout=float(cfg.get("llm_stream_idle_timeout", 180.0)),
        llm_stream_chat=bool(cfg.get("llm_stream_chat", False)),
        provider_error_time_budget=float(cfg.get("provider_error_time_budget", 0.0)),
        save_dir=save_dir,
        env=environment,
    )
    budget_total = (
        None
        if limit_mode == "environment" and os.environ.get("OPENCOLLAB_UNBOUNDED_LIMITS", "").strip().lower()
        in {"1", "true"}
        else budget if budget is not None else cfg.get("budget")
    )
    # Validate the context's existing concurrency inputs before opening the
    # source directory descriptor that the completed context will own.
    max_concurrency = _positive_concurrency(max_concurrency, "max_concurrency")
    if task_concurrency is not None:
        task_concurrency = _positive_concurrency(task_concurrency, "task_concurrency")
    # Working-tree probe over the same workspace the sessions edit, so the
    # workflow can verify a real edit landed before declaring success.
    probe_env = environment
    if probe_env is None:
        probe_env = LocalEnvironment(workspace) if workspace else LocalEnvironment()
        factory._owned_source_environment = probe_env
        factory._env = probe_env
    candidate_root = getattr(probe_env, "workspace", None)
    host_workspace = getattr(probe_env, "host_workspace", None) if candidate_workspace is None else None
    tree_probe = (
        _CandidateSourceTreeProbe(candidate_workspace)
        if candidate_workspace is not None
        else EnvWorkingTreeProbe(probe_env)
    )
    if candidate_workspace is None and isinstance(candidate_root, str) and candidate_root:
        if factory.default_isolation == "docker-session" and supports_docker_candidate_leases(
            environment_providers.get("docker-session")
        ):
            candidate_workspace = DockerCandidateWorkspace(
                probe_env, workspace=candidate_root, owned_save_dir=save_dir,
                providers=environment_providers,
            )
            factory._owned_docker_candidate_workspace = candidate_workspace
        else:
            candidate_workspace = EnvCandidateWorkspace(
                probe_env, workspace=candidate_root, owned_save_dir=save_dir,
            )
        if save_dir is not None and isinstance(probe_env, LocalEnvironment) and candidate_workspace is not None:
            # Source evidence and candidate tracking share the run-record filter.
            tree_probe = _CandidateSourceTreeProbe(
                candidate_workspace, max_diff_chars=MAX_WORKING_TREE_DIFF_CHARS,
            )
    return WorkflowContext(
        factory,
        event_sink=event_sink,
        tracer=tracer,
        max_concurrency=max_concurrency,
        task_concurrency=task_concurrency,
        budget_total=budget_total,
        limit_mode=limit_mode,
        run_id=run_id,
        tree_probe=tree_probe,
        candidate_workspace=candidate_workspace,
        workspace_root=source_root if source_root is not None else workspace,
        host_workspace=host_workspace,
        deadline_monotonic=deadline_monotonic,
        deadline_margin_seconds=deadline_margin_seconds,
    )

def _resolve_spec_fn(spec_or_fn: Any) -> Any:
    """Return the callable workflow function from a spec or a raw function."""
    if isinstance(spec_or_fn, WorkflowSpec):
        return spec_or_fn.fn
    return spec_or_fn
