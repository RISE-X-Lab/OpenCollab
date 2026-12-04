from __future__ import annotations

from collections.abc import Mapping, Sequence
from contextvars import ContextVar
from copy import deepcopy
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Awaitable, Callable, Protocol, runtime_checkable

from opencollab.domain.hooks import HookOutcome
from opencollab.domain.skill import SkillManifest

if TYPE_CHECKING:
    from opencollab.application.scheduler_types import LaunchSpec
    from opencollab.application.tool_execution import DeferredCall, ToolRuntime

class EnvironmentPort(Protocol):
    workspace: str
    host_workspace: str | None
    source_workspace: str | None
    local_filesystem: bool

    @property
    def revoked(self) -> bool:
        ...

    def revoke(self) -> None:
        ...

    async def setup(self, mount_dir: str | None = None) -> str:
        """Prepare the environment and return its ready workspace identity."""
        ...

    async def exec_cmd(self, cmd: str, timeout: float = 120.0, *, input_bytes: bytes | None = None) -> Any:
        ...

    async def read_file(self, path: str) -> str:
        ...

    async def write_file(self, path: str, content: str) -> None:
        ...

    async def write_temp_file(
        self,
        content: str,
        *,
        prefix: str,
        suffix: str = ".tmp",
    ) -> str:
        ...

    async def remove_file(self, path: str) -> None:
        ...

    async def abort(self) -> None:
        """Revoke future side effects and stop owned environment resources."""
        ...

    async def cleanup(self) -> None:
        ...

@runtime_checkable
class DiffCapablePort(Protocol):
    """An environment that can report its accumulated changes as a diff.

    Satisfied by worktree-style environments; the scheduler appends the diff
    to a finished child's result before delivering it to the parent.
    """

    async def get_diff(self) -> str:
        ...

@runtime_checkable
class CapturedChangesDiffPort(Protocol):
    """Optional increment between two complete, previously captured diffs."""

    async def diff_captured(self, before_patch: str, after_patch: str) -> str:
        ...

@runtime_checkable
class RecoverableChangesPort(Protocol):
    """Optional retention of owned changes omitted from a bounded result."""

    def retain_changes(self) -> str:
        """Keep the workspace until a later complete export; return its location."""
        ...

    @property
    def recovery_location(self) -> str | None:
        """The retained workspace location, if a full export is still pending."""
        ...

@runtime_checkable
class WorkingTreeProbe(Protocol):
    """Read-only probe answering "has the working tree changed?".

    Lets an application-layer workflow verify that an agent actually edited the
    tree before it declares a phase/run successful — without importing an
    Environment. The concrete impl (env-backed ``git status --porcelain``) is
    wired in ``adapters``/``bootstrap``/the harness where the env exists; when no
    probe is wired the workflow treats the answer as "unknown" and must not
    hard-block on it.
    """

    async def changed(self) -> bool:
        """True when the working tree has uncommitted changes."""
        ...

class CandidateWorkspaceLeasePort(Protocol):
    """One isolated candidate worktree owned by a workflow call."""

    environment: EnvironmentPort

    async def diff(self, exclude_paths: Sequence[str] = ()) -> str: ...

    async def cleanup(self) -> None: ...

class CandidateWorkspacePort(Protocol):
    """Creates isolated candidates and transactionally adopts one patch."""

    async def acquire(self, label: str) -> CandidateWorkspaceLeasePort: ...

    async def source_diff(self, exclude_paths: Sequence[str] = ()) -> str: ...

    async def restore_source(self, patch: str) -> None: ...

    async def adopt(
        self,
        patch: str,
        preserve_paths: Sequence[str] = (),
    ) -> None: ...

    async def changed_excluding(self, paths: Sequence[str]) -> bool:
        """True when the tree has changes OUTSIDE ``paths`` (e.g. harness-injected
        test files). Empty ``paths`` is equivalent to :meth:`changed`."""
        ...

    async def diff(self) -> str:
        """Complete current-tree evidence, or raise when it cannot be proven."""
        ...

class SafetyPolicyPort(Protocol):
    def check_path(self, target_path: str) -> str:
        ...

    def check_cmd(self, cmd: str) -> None:
        ...

    def is_risky(self, cmd: str) -> bool:
        ...

    def check_cmd_interactive(
        self,
        cmd: str,
        confirm_fn: Callable[[str], Awaitable[bool]] | None = None,
    ) -> Awaitable[None]:
        ...

SafetyPolicyFactory = Callable[[Any], SafetyPolicyPort | None]

class PermissionPort(Protocol):
    async def confirm(self, prompt: str) -> bool:
        ...

class AskUserPort(Protocol):
    """Free-text human input for the ``ask_user`` tool.

    Distinct from ``PermissionPort`` (a yes/no confirm gate): this returns the
    user's answer to an open question. A TUI implementation pauses its live
    render around the prompt; ``None`` is never returned — its presence is the
    signal that a human is reachable, so a wired ask port keeps ``ask_user``
    interactive even in auto-approve (yolo) mode.
    """

    async def ask(self, question: str) -> str:
        ...

class EventPublisherPort(Protocol):
    async def emit(self, event: Any) -> None:
        ...

class ShaperPort(Protocol):
    """Reshapes the message list just before a model call.

    A shaper is a pure transform: given the current messages it returns a new
    list (never mutating the input), applied in ``SessionRunUseCase.call_llm``
    before ``LLMPort.complete``. It bounds what the model *sees* without
    touching the persisted history, so the transcript stays a complete audit
    record. Shapers compose in order via ``ShaperPipeline``.
    """

    def shape(self, messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
        ...

class HookPort(Protocol):
    """Runs the hooks bound to a lifecycle event.

    ``payload`` carries ``hook_event_name`` plus the originating event's data
    (``aid`` and, for tool-scoped events, ``tool``/``args``). Phase-1
    implementations observe only and return an allowing ``HookOutcome``; the
    return type is fixed now so phase-2 blocking (PreToolUse deny) adds no
    signature churn.
    """

    async def fire(self, event_name: str, payload: dict[str, Any]) -> HookOutcome:
        ...

class ToolPort(Protocol):
    """A callable tool: JSON Schema input, string result. A deferrable tool
    (e.g. ``spawn_agent``) returns a ``DeferredCall`` instead when it hands
    work off whose result arrives later.
    """

    name: str
    description: str
    parameters: dict[str, Any]
    default_timeout: float | None
    disable_outer_timeout: bool

    def to_openai_schema(self) -> dict[str, Any]:
        ...

    async def execute_with_runtime(
        self,
        params: dict[str, Any],
        runtime: "ToolRuntime",
    ) -> "str | DeferredCall":
        ...

class VerificationScopedToolPort(Protocol):
    """Optional tool capability for evidence owned by one candidate call."""

    def fork_verification_scope(self, scope: dict[object, Any]) -> ToolPort:
        """Fork observations while sharing the call's scope with sibling tools."""
        ...

class SkillStorePort(Protocol):
    """Discovery + retrieval of skill packages. The reserved plug-point for skills.

    ``list_manifests()`` is the catalog the model reads (name + description per
    skill); ``get_body()`` is the on-invocation retrieval of the full instruction
    body. This is the entire inward-facing contract for skills; concrete stores
    (file-backed, null) live in ``adapters.skills``.
    """

    def list_manifests(self) -> tuple[SkillManifest, ...]:
        """Catalog metadata (name + description) for every available skill."""
        ...

    def get_body(self, name: str) -> str | None:
        """Full instruction body for ``name``, or ``None`` if unknown."""
        ...

class SessionFactoryPort(Protocol):
    """Factory the scheduler uses to build sessions.

    Bootstrap binds this to the concrete builders so the scheduler layer does
    not import ``opencollab.application.session.Session`` or know how a session
    is wired (env, tools, prompt, store). The returned session is driven through
    ``add_user_message`` / ``run_loop`` / ``apply_launch`` and read via
    ``used_tokens``.
    """

    def build_spawn_session(
        self,
        *,
        role: str,
        env: EnvironmentPort,
        budget: int | None,
        max_steps: int = 50,
        aid: int = -1,
        scheduler: SchedulerPort | None = None,
        task: str | None = None,
        context: str = "",
    ) -> Any:
        ...

    def create_lead_session(
        self,
        *,
        scheduler: SchedulerPort,
        launch: LaunchSpec,
        budget: int,
        aid: int = 0,
    ) -> Any:
        """Build agent 0 (the lead / init process).

        The factory owns all construction detail — local environment, tool
        bundle (including the spawn tools bound to ``scheduler``), prompt, and
        store. ``launch`` carries persistence locations; the factory uses only
        ``launch.auto_save_path`` (subscriber wiring) and leaves resume/seed to
        the scheduler via ``Session.apply_launch``.
        """
        ...

class WorkflowSessionFactoryPort(Protocol):
    """Factory the workflow engine uses to build one-shot agent sessions.

    Bootstrap binds this to the concrete ``build_session`` builder so the
    ``WorkflowContext`` engine never imports ``Session`` or knows how a session
    is wired. The returned session is duck-typed and driven through
    ``add_user_message`` / ``run_loop`` and read via ``used_tokens`` and
    ``state.messages`` — no inheritance contract beyond those names.
    """

    def resolve_tool_preset(self, name: str) -> Sequence[ToolPort]:
        ...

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
        ...    # ``thinking`` None -> factory default; False -> force reasoning off.

    async def execute_verification(
        self,
        tool: ToolPort,
        params: Mapping[str, object],
        *,
        environment: EnvironmentPort | None = None,
    ) -> str:
        """Execute one verification tool without creating an LLM session."""
        ...

    async def acquire_isolated_env(
        self, *, label: str | None = None, environment: EnvironmentPort | None = None
    ) -> Any:
        """Hand out a workspace of this agent's own, for ``isolation=True``.

        Separate from ``build_workflow_session`` because acquiring one is I/O —
        it checks out a working tree — while building a session is not, and the
        engine calls this only for the agents a script asked to isolate. What
        the returned object is stays the factory's business; the engine only
        passes it back as ``env``.

        The factory owns the lifetime: every environment handed out here is
        released when the run ends, so a script that isolates an agent does not
        also have to clean up after it.
        """
        ...

class SchedulerPort(Protocol):
    """Port for the scheduler — called by tools to spawn agents."""

    async def adopt_agent(self, from_aid: int, aid: int) -> str:
        """Apply a completed direct coder child's captured changes."""
        ...

    async def spawn(
        self,
        parent_aid: int,
        role: str,
        task: str,
        context: str = "",
        tool_call_id: str | None = None,
    ) -> int:
        """Non-blocking spawn. Returns aid immediately.

        ``tool_call_id`` ties the child to the parent's pending row so its
        completion re-activates the suspended parent; ``None`` is fire-and-forget.
        """
        ...

    def inflight_spawn(
        self,
        role: str,
        task: str,
        *,
        parent_aid: int = 0,
        context: str = "",
    ) -> int | None:
        """The aid handling this parent's exact delegated work, if any.

        Lets the spawn tool refuse only a duplicate single-flight from the same
        parent/context, not distinct delegations that happen to share task text.
        """
        ...

    @property
    def budget_exhausted(self) -> bool:
        """True once the team's *aggregate* spend has reached the global cap.

        Lets a session's precheck enforce the global ceiling as defense-in-depth
        without importing the concrete scheduler.
        """
        ...

    async def spawn_with_review(
        self,
        parent_aid: int,
        task: str,
        context: str = "",
        max_iterations: int = 3,
    ) -> str:
        """Blocking review loop. Returns final result."""
        ...

    async def send_message(self, from_aid: int, to_aid: int, summary: str, content: str) -> str:
        """Queue a teammate message for async delivery and return an acknowledgement."""
        ...

    def team_snapshot(self) -> list[dict[str, Any]]:
        """Read-only roster: one dict per agent (aid, role, parent_aid, phase, busy)."""
        ...

class CompletionUsage(Protocol):
    """Token accounting attached to a completion."""

    @property
    def input_tokens(self) -> int:
        ...

    @property
    def total_tokens(self) -> int:
        ...

class CompletionResponse(Protocol):
    """Structural contract for one LLM completion result.

    Exactly the attributes the run loop dereferences — adapter response types
    (e.g. ``adapters.llm.LLMResponse``) satisfy it without this layer importing
    them. ``tool_calls`` holds OpenAI-shaped dicts (``id`` + ``function``).
    """

    @property
    def content(self) -> str | None:
        ...

    @property
    def tool_calls(self) -> list[dict[str, Any]]:
        ...

    @property
    def usage(self) -> CompletionUsage:
        ...

    @property
    def finish_reason(self) -> str | None:
        ...

    @property
    def reasoning(self) -> str | None:
        """Provider chain-of-thought, if any (recorded to the trajectory).

        Optional: implementations may omit it (the run loop reads it
        defensively via ``getattr``).
        """
        ...

    @property
    def provider_items(self) -> list[dict[str, Any]]:
        """Provider-native items retained for auditable local replay."""
        ...

    @property
    def provider_model(self) -> str | None:
        """Provider-confirmed model identity, if the wire protocol reports it."""
        ...

    @property
    def transport_timing(self) -> dict[str, Any] | None:
        """When this response's first protocol event arrived, or why it was unmeasured.

        Optional, like ``reasoning``: implementations may omit it and the run
        loop reads it defensively via ``getattr``.
        """
        ...

class _NativeCompletionCapability:
    def __get__(self, instance: object, owner: type) -> bool:
        return True


class _NativeRequestAdmission:
    def __get__(self, instance: Any, owner: type) -> bool:
        return instance is not None and instance.request_pool is not None


# Native clients support these callbacks through their completion signature.
_NATIVE_COMPLETION_CAPABILITY = _NativeCompletionCapability()
_NATIVE_REQUEST_ADMISSION = _NativeRequestAdmission()


@dataclass
class _NativeCompletionControls:
    admission_callback: Callable[[], None] | None
    callbacks: dict[str, Callable[..., Any]]
    legacy_request_key: object = field(default_factory=object, init=False)

    def prepare_messages(self, messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
        if self.admission_callback is not None:
            return messages
        return [_LegacyCompletionMessage(message, self.legacy_request_key) for message in messages]

    def matches(self, messages: list[dict[str, Any]], on_admitted: Callable[[], None] | None) -> bool:
        if self.admission_callback is not None:
            return on_admitted is self.admission_callback
        return any(
            isinstance(message, _LegacyCompletionMessage) and message.request_key is self.legacy_request_key
            for message in messages
        )


class _LegacyCompletionMessage(dict[str, Any]):
    __slots__ = ("request_key",)

    def __init__(self, message: dict[str, Any], request_key: object) -> None:
        super().__init__(message)
        self.request_key = request_key

    def __deepcopy__(self, memo: dict[int, Any]) -> _LegacyCompletionMessage:
        # Keep request identity when legacy routes copy messages before editing them.
        result = _LegacyCompletionMessage({}, self.request_key)
        memo[id(self)] = result
        result.update(deepcopy(dict(self), memo))
        return result


_native_completion_controls: ContextVar[_NativeCompletionControls | None] = ContextVar(
    "native_completion_controls", default=None,
)


class ProviderTerminalEventError(RuntimeError):
    code: str | None = None


class LLMPort(Protocol):
    """LLM client surface used by the session run loop and compaction."""

    async def complete(
        self,
        messages: list[dict[str, Any]],
        *,
        tools: list[dict[str, Any]] | None = None,
        temperature: float = 0.0,
        thinking: bool = False,
        thinking_params: dict[str, Any] | None = None,
        reasoning_effort: str | None = None,
        tool_choice: Any = None,
        top_p: float | None = None,
        max_output_tokens: int | None = None,
        response_session_id: str | None = None,
    ) -> CompletionResponse:
        ...

@runtime_checkable
class ThinkingPrefixPort(Protocol):
    """Optional native-thinking constraint on client-side history edits."""

    @property
    def requires_thinking_prefix(self) -> bool:
        ...

@runtime_checkable
class RequestTokenEstimatorPort(Protocol):
    """Optional provider-aware input reservation for adapted request history."""

    def estimate_request_tokens(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
        *,
        thinking: bool = False,
        thinking_params: dict[str, Any] | None = None,
    ) -> int:
        ...

@runtime_checkable
class ContextTokenEstimatorPort(Protocol):
    """Optional additive sizing of the selected provider's message projection."""

    def estimate_context_tokens(
        self,
        messages: list[dict[str, Any]],
        *,
        thinking: bool = False,
        thinking_params: dict[str, Any] | None = None,
    ) -> int:
        ...

@runtime_checkable
class RequestOutputRequirementPort(Protocol):
    """Optional output floor for a valid configured provider request."""

    def minimum_output_tokens(
        self,
        *,
        max_output_tokens: int,
        thinking: bool = False,
        thinking_params: dict[str, Any] | None = None,
    ) -> int:
        """Validate the configured limit and return its legal output floor.

        Called before the session budget reduces ``max_output_tokens``.
        Invalid configuration raises its ordinary configuration error.
        """
        ...

@dataclass
class _CheckpointPublication:
    path: str
    defer_journal_reset: bool = False
    visible: bool = False
    synced: bool = False


_checkpoint_publication: ContextVar[_CheckpointPublication | None] = ContextVar(
    "checkpoint_publication", default=None,
)

_AUTOSAVE_EXPORT_SOURCE_SEQUENCE = "_autosave_export_source_sequence"


class SessionStorePort(Protocol):
    """Message persistence surface (structured JSON per agent)."""

    def save(
        self,
        path: str,
        messages: list[dict[str, Any]],
        *,
        meta: dict[str, Any] | None = None,
    ) -> None:
        ...

    def load_messages(
        self,
        path: str,
        system_prompt: str,
    ) -> list[dict[str, Any]]:
        ...

    def save_manifest(self, path: str, manifest: dict[str, Any]) -> None:
        ...

@runtime_checkable
class SnapshotStorePort(Protocol):
    """Optional complete-session snapshot reader."""

    def load_snapshot(
        self,
        path: str,
        system_prompt: str,
    ) -> dict[str, Any]:
        ...

@runtime_checkable
class AutosaveOwnershipStorePort(Protocol):
    def try_autosave_lock(
        self, path: str, *, expected_sequence: int | None = None,
    ) -> Callable[[], None] | None:
        """Return a release callback, or None if busy.

        Raise SnapshotSequenceConflict if durable state exceeds expected_sequence.
        """
        ...

_autosave_journal_contention: ContextVar[Callable[[], None] | None] = ContextVar(
    "_autosave_journal_contention", default=None,
)

@runtime_checkable
class JournalSnapshotStorePort(Protocol):
    """Optional incremental autosave writer with atomic compaction."""

    def has_snapshot(self, path: str) -> bool:
        ...

    def append_snapshot_delta(
        self,
        path: str,
        *,
        sequence: int,
        replace_from: int,
        messages: list[dict[str, Any]],
        meta: dict[str, Any],
        seen_result_hashes_reset: bool = False,
        seen_result_hashes_added: list[str] | None = None,
    ) -> None:
        ...

    def checkpoint_snapshot(
        self,
        path: str,
        messages: list[dict[str, Any]],
        *,
        meta: dict[str, Any],
        sequence: int,
    ) -> None:
        ...

class SnapshotCapacityError(ValueError):
    """An encoded snapshot exceeds the store's write limit."""


class SnapshotSequenceConflict(ValueError):
    """The requested cursor conflicts with a durable snapshot or delta."""


@runtime_checkable
class SnapshotReplacementStorePort(Protocol):
    def append_snapshot_replacement(
        self,
        path: str,
        messages: list[dict[str, Any]],
        *,
        meta: dict[str, Any],
        sequence: int,
        reject_conflicts: bool = False,
    ) -> bool:
        """Return whether the replacement was appended at a new durable cursor."""
        ...

class TracePort(Protocol):
    """Trajectory recorder surface."""

    def log_step(
        self,
        *,
        step_type: str,
        payload: dict[str, Any],
        tokens: int = 0,
        latency: float = 0.0,
    ) -> None:
        ...

    def flush(self) -> None:
        ...

TokenEstimatorPort = Callable[[list[dict[str, Any]]], int]

class WorktreePoolPort(Protocol):
    """Per-spawn worktree environment lifecycle."""

    async def adopt(self, patch: str) -> None:
        """Apply an increment to the delivery workspace, preserving its index."""
        ...

    async def acquire(self, role: str, *, source: EnvironmentPort | None = None) -> Any:
        ...

    async def release(self) -> None:
        ...

    async def release_env(self, env: EnvironmentPort) -> None:
        ...
