"""Agent — stateless configuration template.

First Principle: Agent = LLM config + System Prompt + Tools.
Agent holds NO state. State lives in Session.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from opencollab.domain.identity import validate_role_identity
from opencollab.domain.tools import (
    ToolSpec,
    tool_name_collision_key,
    validate_unique_tool_names,
)

DEFAULT_MAX_TOKENS_PER_STEP = 8_192

@dataclass
class Agent:
    """A stateless agent definition reusable across sessions.

    ``api_key`` overrides environment credentials. ``base_url`` overrides the
    provider endpoint. ``top_p=None`` keeps provider defaults, while an explicit
    value in 0..1 sends the sampling control.
    ``thinking_params`` supplies the native reasoning switch even when
    ``thinking`` is off. ``tool_choice=None`` leaves the provider's default choice.
    """

    name: str
    system_prompt: str
    tools: list[ToolSpec] = field(default_factory=list)
    model: str = "gpt-4o"
    provider: str = "openai"
    wire_protocol: str = "chat_completions"
    fold_startup_system_messages: bool = False
    api_key: str | None = None
    auth_token: str | None = field(default=None, repr=False, kw_only=True)
    base_url: str | None = None
    context_window: int | None = None
    logical_model: str | None = field(default=None, kw_only=True)
    request_pool: str | None = field(default=None, kw_only=True)
    request_capacity: int | None = field(default=None, kw_only=True)
    max_tokens_per_step: int = DEFAULT_MAX_TOKENS_PER_STEP
    temperature: float = 0.0
    top_p: float | None = None
    thinking: bool = False
    thinking_params: dict = field(default_factory=dict)
    reasoning_effort: str | None = None
    llm_connect_timeout: float = 30.0
    llm_first_event_timeout: float | None = 180.0
    llm_stream_idle_timeout: float | None = 180.0
    tool_choice: Any = None
    llm_max_retries: int = 3
    provider_error_time_budget: float = 0.0
    reasoning_effort_policy: str = "configured"
    # Some endpoints expose reasoning only when streamed. Keep streaming opt-in
    # because it changes the request body.
    llm_stream_chat: bool = False
    # Direct Agent callers supply their own protocol. Bootstrap marks the
    # compatibility default separately to preserve ordinary request shapes.
    thinking_params_explicit: bool = True

    def __post_init__(self) -> None:
        self.name = validate_role_identity(self.name)
        self._validate_tool_names()

    def _validate_tool_names(self) -> None:
        names = [
            name
            for tool in self.tools
            if isinstance((name := getattr(tool, "name", None)), str)
        ]
        validate_unique_tool_names(names)

    def tool_schemas(self) -> list[dict]:
        """Generate OpenAI-format tool schemas for LLM function calling."""
        self._validate_tool_names()
        return [t.to_openai_schema() for t in self.tools]

    def find_tool(self, name: str) -> ToolSpec | None:
        """Case-insensitive tool lookup (ref: opencode's tool repair logic)."""
        self._validate_tool_names()
        try:
            key = tool_name_collision_key(name)
        except ValueError:
            return None
        for t in self.tools:
            if tool_name_collision_key(t.name) == key:
                return t
        return None
