"""Anthropic request building, response parsing, and message conversion.

The session keeps history in OpenAI message format; this module converts it
to Anthropic's format on the way out.
"""

from __future__ import annotations

import copy
import inspect
import json
import re
from typing import Any, Callable

from opencollab.adapters.llm._attempt_usage import _combine_attempt_usage, _optional_usage_int
from opencollab.adapters.llm.first_token import NOT_STREAMED, begin_attempt
from opencollab.adapters.llm.retry import RetryTimeBudget, with_retry
from opencollab.adapters.llm.tool_contracts import (
    NormalizedToolChoice,
    normalize_function_tools,
    normalize_tool_choice,
    validate_tool_choice_target,
)
from opencollab.adapters.llm.types import (
    DEFAULT_MAX_OUTPUT_TOKENS,
    LLMResponse,
    Usage,
    model_capabilities,
    rescue_empty_turn,
    to_plain_data,
)
from opencollab.domain.token_estimation import estimate_request_tokens, estimate_tokens

_ANTHROPIC_REASONING_EFFORTS = frozenset({"low", "medium", "high", "xhigh", "max"})
_USAGE_COUNTERS = ("input_tokens", "output_tokens", "cache_read_input_tokens", "cache_creation_input_tokens")
_ANTHROPIC_VERSION_RE = re.compile(
    r"^claude-(?P<family>opus|sonnet|haiku|fable|mythos)-"
    r"(?P<major>\d+)(?:-(?P<minor>\d+))?(?:-|$)"
)

def _anthropic_model_version(model: str) -> tuple[str, int, int] | None:
    leaf = model.strip().lower().rsplit("/", 1)[-1]
    # Strip the snapshot date before reading version components.
    leaf = re.sub(r"-\d{8}$", "", leaf)
    match = _ANTHROPIC_VERSION_RE.match(leaf)
    if match is None:
        return None
    return (
        match.group("family"),
        int(match.group("major")),
        int(match.group("minor") or 0),
    )

def _anthropic_requires_default_sampling(model: str) -> bool:
    """Whether a known native Claude model rejects non-default sampling."""
    leaf = model.strip().lower().rsplit("/", 1)[-1]
    if leaf.startswith("claude-mythos-preview"):
        return True
    version = _anthropic_model_version(model)
    if version is None:
        return False
    _, major, minor = version
    return major >= 5 or (major == 4 and minor >= 7)

def _anthropic_checks_thinking_prefix(model: str) -> bool:
    version = _anthropic_model_version(model)
    if version is None:
        return False
    family, major, minor = version
    return ((family == "fable" and (major, minor) >= (5, 1))
            or (family in {"opus", "sonnet", "haiku"} and (major, minor) >= (5, 5)))

def _anthropic_defaults_to_thinking(model: str) -> bool:
    leaf = model.strip().lower().rsplit("/", 1)[-1]
    if leaf.startswith("claude-mythos-preview"):
        return True
    version = _anthropic_model_version(model)
    return version is not None and version[1] >= 5

def _anthropic_thinking_is_always_on(model: str) -> bool:
    leaf = model.strip().lower().rsplit("/", 1)[-1]
    if leaf.startswith("claude-mythos-preview"):
        return True
    version = _anthropic_model_version(model)
    return (
        version is not None
        and (
            (version[0] in {"fable", "mythos"} and version[1] >= 5)
            or version == ("opus", 5, 5)
        )
    )

def _validate_anthropic_thinking_mode(model: str, thinking_type: str) -> None:
    """Reject mode and native-model combinations known to return HTTP 400."""
    version = _anthropic_model_version(model)
    if thinking_type == "between_tools" and version != ("sonnet", 5, 5):
        raise ValueError(f"Anthropic model {model!r} does not support between_tools thinking")
    if (
        thinking_type == "enabled"
        and version is not None
        and _anthropic_requires_default_sampling(model)
    ):
        raise ValueError(f"Anthropic model {model!r} requires adaptive thinking")
    if thinking_type == "adaptive" and version is not None:
        _, major, minor = version
        if major < 4 or (major == 4 and minor < 6):
            raise ValueError(f"Anthropic model {model!r} does not support adaptive thinking")

def _anthropic_tool_choice(
    tool_choice: NormalizedToolChoice | None,
) -> dict[str, Any] | None:
    """Map OpenAI-style ``tool_choice`` values to Anthropic's dict form.

    Anthropic expects ``{"type": "auto"|"any"|"tool"}``; OpenAI's ``"required"``
    (force *some* tool) maps to ``"any"``. A named OpenAI function choice maps
    to ``{"type": "tool", "name": ...}``. ``None`` keeps the API default.
    """
    if tool_choice is None:
        return None
    if tool_choice.mode == "none":
        return {"type": "none"}
    if tool_choice.mode == "required":
        return {"type": "any"}
    if tool_choice.mode == "auto":
        return {"type": "auto"}
    return {"type": "tool", "name": tool_choice.name}

def _anthropic_thinking_kwargs(
    thinking_params: dict | None,
    *,
    model: str,
    max_tokens: int,
) -> dict[str, Any]:
    """Validate provider-native thinking settings for one Anthropic request."""
    if not isinstance(thinking_params, dict) or not thinking_params:
        raise ValueError(
            "Anthropic thinking requires provider-native thinking_params"
        )

    unknown = set(thinking_params) - {"thinking", "output_config"}
    if unknown:
        names = ", ".join(sorted(map(str, unknown)))
        raise ValueError(f"unsupported Anthropic thinking parameter(s): {names}")

    thinking_config = thinking_params.get("thinking")
    if not isinstance(thinking_config, dict):
        raise ValueError("Anthropic thinking_params.thinking must be an object")
    thinking_type = thinking_config.get("type")
    if not isinstance(thinking_type, str) or thinking_type not in {
        "enabled",
        "adaptive",
        "between_tools",
    }:
        raise ValueError(
            "Anthropic thinking_params.thinking.type must be enabled, adaptive, or between_tools"
        )
    _validate_anthropic_thinking_mode(model, thinking_type)
    allowed_thinking = {"type"}
    if thinking_type in {"enabled", "adaptive"}:
        allowed_thinking.add("display")
    if thinking_type == "enabled":
        allowed_thinking.add("budget_tokens")
    unknown_thinking = set(thinking_config) - allowed_thinking
    if unknown_thinking:
        names = ", ".join(sorted(map(str, unknown_thinking)))
        raise ValueError(f"unsupported Anthropic thinking field(s): {names}")
    display = thinking_config.get("display")
    if display is not None and (
        not isinstance(display, str) or display not in {"summarized", "omitted"}
    ):
        raise ValueError("Anthropic thinking display must be summarized or omitted")

    if thinking_type == "enabled":
        budget = thinking_config.get("budget_tokens")
        requires_budget = model_capabilities(model).requires_anthropic_thinking_budget
        if (requires_budget or "budget_tokens" in thinking_config) and (
            isinstance(budget, bool) or not isinstance(budget, int)
        ):
            raise ValueError(
                "Anthropic manual thinking requires an integer budget_tokens"
            )
        if requires_budget and budget < 1024:
            raise ValueError("Anthropic thinking budget_tokens must be at least 1024")
        if requires_budget and budget >= max_tokens:
            raise ValueError(
                "Anthropic thinking budget_tokens must be less than max_output_tokens"
            )
    request = {"thinking": copy.deepcopy(thinking_config)}
    if "output_config" in thinking_params:
        output_config = thinking_params["output_config"]
        if not isinstance(output_config, dict):
            raise ValueError("Anthropic thinking_params.output_config must be an object")
        unknown_output = set(output_config) - {"effort", "format"}
        if unknown_output:
            names = ", ".join(sorted(map(str, unknown_output)))
            raise ValueError(f"unsupported Anthropic output_config field(s): {names}")
        if "effort" in output_config:
            effort = output_config["effort"]
            if not isinstance(effort, str) or effort not in {
                "low",
                "medium",
                "high",
                "xhigh",
                "max",
            }:
                raise ValueError("unsupported Anthropic output_config.effort")
        if "format" in output_config:
            _validate_anthropic_output_format(output_config["format"])
        request["output_config"] = copy.deepcopy(output_config)
    return request

def _validate_anthropic_output_format(value: Any) -> None:
    """Validate the JSON-schema output format accepted by Anthropic."""
    if not isinstance(value, dict) or set(value) != {"type", "schema"}:
        raise ValueError("Anthropic output_config.format requires type and schema")
    if value["type"] != "json_schema" or not isinstance(value["schema"], dict):
        raise ValueError("Anthropic output_config.format must contain a JSON schema")

def _minimum_output_tokens(
    model: str, *, max_output_tokens: int, thinking: bool, thinking_params: dict | None,
) -> int:
    """Validate configured thinking before a session applies its budget cap."""
    if not thinking:
        return 1
    request = _anthropic_thinking_kwargs(thinking_params, model=model, max_tokens=max_output_tokens)
    config = request["thinking"]
    if config["type"] == "enabled" and model_capabilities(model).requires_anthropic_thinking_budget:
        return config["budget_tokens"] + 1
    return 1

def _merge_anthropic_reasoning_effort(
    request: dict[str, Any],
    reasoning_effort: str | None,
) -> None:
    """Merge the provider-agnostic effort into Anthropic output_config."""
    if reasoning_effort is None:
        return
    if reasoning_effort not in _ANTHROPIC_REASONING_EFFORTS:
        raise ValueError("unsupported Anthropic reasoning_effort")
    output_config = copy.deepcopy(request.get("output_config") or {})
    native_effort = output_config.get("effort")
    if native_effort is not None and native_effort != reasoning_effort:
        raise ValueError(
            "reasoning_effort conflicts with thinking_params.output_config.effort"
        )
    output_config["effort"] = reasoning_effort
    request["output_config"] = output_config

def _estimate_request_tokens(messages: list[dict], tools: list[dict] | None) -> int:
    """Reserve the native input projection with the shared framing allowances."""
    system_parts, anthropic_messages = convert_to_anthropic_messages(messages)
    converted_tools = [_convert_tool(tool) for tool in normalize_function_tools(tools)]
    system = "\n\n".join(system_parts) if system_parts else None
    return _estimate_native_request_tokens(anthropic_messages, converted_tools, system)

def _estimate_native_request_tokens(
    anthropic_messages: list[dict], converted_tools: list[dict] | None, system: str | None,
) -> int:
    if system is not None:
        anthropic_messages = [{"role": "system", "content": system}, *anthropic_messages]
    return estimate_request_tokens(anthropic_messages, converted_tools)

def _build_request_kwargs(
    model: str,
    messages: list[dict],
    tools: list[dict] | None,
    temperature: float,
    thinking: bool = False,
    thinking_params: dict | None = None,
    tool_choice: Any = None,
    top_p: float | None = None,
    max_output_tokens: int | None = None,
    reasoning_effort: str | None = None,
) -> dict[str, Any]:
    system_parts, anthropic_messages = convert_to_anthropic_messages(messages)
    max_tokens = int(max_output_tokens or DEFAULT_MAX_OUTPUT_TOKENS)
    thinking_kwargs = (
        _anthropic_thinking_kwargs(
            thinking_params,
            model=model,
            max_tokens=max_tokens,
        )
        if thinking
        else {}
    )
    _merge_anthropic_reasoning_effort(thinking_kwargs, reasoning_effort)
    version = _anthropic_model_version(model)
    if (
        not thinking
        and (reasoning_effort is None or version in {("sonnet", 5, 5), ("opus", 5, 5)})
        and _anthropic_defaults_to_thinking(model)
    ):
        if _anthropic_thinking_is_always_on(model):
            raise ValueError(
                f"Anthropic model {model!r} cannot disable adaptive thinking. "
                'set thinking=True with thinking_params={"thinking": {"type": "adaptive"}}'
            )
        thinking_kwargs["thinking"] = {
            "type": "between_tools" if version == ("sonnet", 5, 5)
            else "disabled"
        }

    if (
        thinking_kwargs.get("thinking", {}).get("type") == "between_tools"
        and thinking_kwargs.get("output_config", {}).get("effort") in {"xhigh", "max"}
    ):
        raise ValueError("Anthropic between_tools thinking requires effort high or lower")

    if not thinking and model_capabilities(model).chat_thinking_protocol == "thinking.type":
        thinking_kwargs["thinking"] = {"type": "disabled"}

    kwargs: dict[str, Any] = {
        "model": model,
        "messages": anthropic_messages,
        "max_tokens": max_tokens,
    }
    # Anthropic requires the default temperature while thinking is enabled.
    # Omitting it also works for compatible gateways and avoids turning the
    # ordinary OpenCollab temperature default into a provider-side 400.
    default_sampling_only = _anthropic_requires_default_sampling(model)
    if default_sampling_only and top_p == 0.99:
        top_p = None
    claude_4_sampling = version is not None and version[0] in {"opus", "sonnet", "haiku"} and version[1] == 4
    # Claude 4 accepts at most one of temperature and top_p.
    if not thinking and not default_sampling_only and (top_p is None or not claude_4_sampling):
        kwargs["temperature"] = temperature
    if thinking and top_p is not None:
        sampling_claude_4 = (
            version is not None
            and version[0] in {"opus", "sonnet", "haiku"}
            and version[1] == 4
            and not default_sampling_only
            and (
                thinking_kwargs.get("thinking", {}).get("type") == "enabled"
                or version in {("opus", 4, 6), ("sonnet", 4, 6)}
            )
        )
        if not (sampling_claude_4 or model_capabilities(model).supports_anthropic_thinking_top_p):
            raise ValueError("Anthropic thinking requires the provider-default top_p")
        if isinstance(top_p, bool) or not 0.95 <= top_p <= 1.0:
            raise ValueError("Anthropic thinking top_p must be between 0.95 and 1.0")
    if default_sampling_only and top_p is not None and top_p != 1.0:
        raise ValueError(
            f"Anthropic model {model!r} requires the provider-default top_p"
        )
    if top_p is not None and not default_sampling_only:
        kwargs["top_p"] = top_p
    if system_parts:
        kwargs["system"] = "\n\n".join(system_parts)
    converted_tools = normalize_function_tools(tools)
    normalized_choice = normalize_tool_choice(tool_choice)
    validate_tool_choice_target(normalized_choice, converted_tools)
    if converted_tools:
        kwargs["tools"] = [_convert_tool(tool) for tool in converted_tools]
        choice = _anthropic_tool_choice(normalized_choice)
        if choice is not None:
            if (
                thinking_kwargs.get("thinking", {}).get("type") == "enabled"
                and not model_capabilities(model).supports_anthropic_thinking_forced_tool_choice
                and choice.get("type") in {"any", "tool"}
            ):
                choice = {"type": "auto"}
            kwargs["tool_choice"] = choice
    kwargs.update(thinking_kwargs)
    return kwargs

def _convert_tool(tool: dict) -> dict:
    """Convert an OpenAI function-tool definition to Anthropic's schema."""
    func = tool["function"]
    converted = {
        "name": func["name"],
        "description": func.get("description", ""),
        "input_schema": func.get("parameters", {"type": "object", "properties": {}}),
    }
    if "strict" in func:
        converted["strict"] = func["strict"]
    return converted

async def complete_anthropic(
    client: Any,
    model: str,
    messages: list[dict],
    tools: list[dict] | None,
    temperature: float,
    max_retries: int,
    thinking: bool = False,
    thinking_params: dict | None = None,
    tool_choice: Any = None,
    top_p: float | None = None,
    max_output_tokens: int | None = None,
    reasoning_effort: str | None = None,
    provider_error_time_budget: RetryTimeBudget | None = None,
    before_attempt: Callable[[], int | None] | None = None,
    on_attempt_usage: Callable[[Usage], None] | None = None,
) -> LLMResponse:
    """Single-shot completion against the Anthropic API."""
    kwargs = _build_request_kwargs(
        model,
        messages,
        tools,
        temperature,
        thinking,
        thinking_params,
        tool_choice,
        top_p,
        max_output_tokens,
        reasoning_effort,
    )

    failed_usages: list[Usage | None] = []

    def prepare_attempt() -> None:
        if before_attempt is not None and (limit := before_attempt()) is not None:
            kwargs["max_tokens"] = int(limit or DEFAULT_MAX_OUTPUT_TOKENS)

    def report_failure(_exc: BaseException) -> None:
        if failed_usages and (usage := failed_usages[-1]) is not None and on_attempt_usage is not None:
            on_attempt_usage(usage)

    def estimate_input() -> int:
        return _estimate_native_request_tokens(kwargs["messages"], kwargs.get("tools"), kwargs.get("system"))

    async def request_once() -> LLMResponse:
        resp = None
        try:
            begin_attempt(streamed=False, unavailable_reason=NOT_STREAMED)
            create = client.messages.create
            resp = await create(**_sdk_sampling_kwargs(create, kwargs))
            return _parse_response(resp, estimate_input=estimate_input)
        except BaseException as exc:
            failed_usages.append(_failed_attempt_usage(resp, exc))
            raise

    try:
        response = await with_retry(
            request_once,
            max_retries=max_retries,
            retry_time_budget=provider_error_time_budget,
            before_attempt=prepare_attempt,
            on_failure=report_failure,
        )
    except BaseException as exc:
        usage = _combine_attempt_usage(failed_usages)
        if usage is not None:
            exc.usage = usage
        raise
    if failed_usages:
        response.usage = _combine_attempt_usage([*failed_usages, response.usage])
    return response

def _sdk_sampling_kwargs(create: Any, kwargs: dict[str, Any]) -> dict[str, Any]:
    """Preserve supported sampling on SDKs that moved it to extra_body."""
    sampling = {name: kwargs[name] for name in ("temperature", "top_p") if name in kwargs}
    if not sampling:
        return kwargs
    parameters = inspect.signature(create).parameters
    if any(parameter.kind is inspect.Parameter.VAR_KEYWORD for parameter in parameters.values()):
        return kwargs
    moved = {name: value for name, value in sampling.items() if name not in parameters}
    if not moved:
        return kwargs
    return {
        **{name: value for name, value in kwargs.items() if name not in moved},
        "extra_body": {**kwargs.get("extra_body", {}), **moved},
    }

def _parse_response(resp: Any, *, estimate_input: Callable[[], int] | None = None) -> LLMResponse:
    content = ""
    thinking_text = ""
    provider_content: list[dict[str, Any]] = []
    has_thinking = False
    tool_calls = []
    for block in resp.content:
        provider_content.append(_serialize_content_block(block))
        if block.type == "text":
            content += _text_or_empty(getattr(block, "text", None))
        elif block.type == "thinking":
            thinking_text += _text_or_empty(getattr(block, "thinking", None))
            has_thinking = True
        elif block.type == "redacted_thinking":
            has_thinking = True
        elif block.type == "tool_use":
            tool_calls.append({
                "id": block.id,
                "type": "function",
                "function": {"name": block.name, "arguments": json.dumps(block.input)},
            })

    def estimate_output() -> int:
        generated = [content, thinking_text]
        for call in tool_calls:
            function = call["function"]
            generated.extend((function["name"], function["arguments"]))
        text = "".join(generated)
        return estimate_tokens(text) if text else 0

    usage = _parse_usage(
        getattr(resp, "usage", None), estimate_input=estimate_input, estimate_output=estimate_output,
    )
    # Keep the thinking text for trajectory observability; the shared rescue
    # rung falls back to it only when the turn is otherwise empty.
    reasoning = thinking_text or None
    content, content_from_reasoning = rescue_empty_turn(content, tool_calls, reasoning)

    return LLMResponse(
        content=content or None,
        tool_calls=tool_calls,
        usage=usage,
        finish_reason=resp.stop_reason,
        reasoning=reasoning,
        content_from_reasoning=content_from_reasoning,
        provider_model=(
            value
            if isinstance((value := getattr(resp, "model", None)), str) and value
            else None
        ),
        provider_state=(
            {"anthropic_content": provider_content}
            if has_thinking or tool_calls
            else None
        ),
    )

def _text_or_empty(value: Any) -> str:
    """Normalize nullable text fields emitted by compatible gateways."""
    return value if isinstance(value, str) else ""

def _serialize_content_block(block: Any) -> dict[str, Any]:
    """Return a JSON-safe Anthropic block for an unchanged later request."""
    if hasattr(block, "model_dump"):
        payload = block.model_dump(mode="json", exclude_none=True)
        if isinstance(payload, dict):
            if payload.get("type") == "text":
                payload["text"] = _text_or_empty(payload.get("text"))
            elif payload.get("type") == "thinking":
                payload["thinking"] = _text_or_empty(payload.get("thinking"))
            return payload
    if isinstance(block, dict):
        return copy.deepcopy(block)
    if block.type == "text":
        return {"type": "text", "text": _text_or_empty(getattr(block, "text", None))}
    if block.type == "thinking":
        payload = {
            "type": "thinking",
            "thinking": _text_or_empty(getattr(block, "thinking", None)),
        }
        signature = getattr(block, "signature", None)
        if signature is not None:
            payload["signature"] = signature
        return payload
    if block.type == "redacted_thinking":
        return {"type": "redacted_thinking", "data": getattr(block, "data", "")}
    return {
        "type": "tool_use",
        "id": block.id,
        "name": block.name,
        "input": copy.deepcopy(block.input),
    }

def _parse_usage(
    usage: Any,
    *,
    estimate_input: Callable[[], int] | None = None,
    estimate_output: Callable[[], int] | None = None,
) -> Usage:
    raw = {
        key: usage.get(key) if isinstance(usage, dict) else getattr(usage, key, None)
        for key in (*_USAGE_COUNTERS, "output_tokens_details")
    }
    uncached_input = _optional_usage_int(raw, "input_tokens")
    output = _optional_usage_int(raw, "output_tokens")
    if uncached_input is not None:
        for key in ("cache_read_input_tokens", "cache_creation_input_tokens"):
            if raw[key] is None:
                raw[key] = 0
    cache_read = _optional_usage_int(raw, "cache_read_input_tokens")
    cache_creation = _optional_usage_int(raw, "cache_creation_input_tokens")
    raw["output_tokens_details"] = to_plain_data(raw["output_tokens_details"])
    thinking_tokens = _optional_usage_int(raw["output_tokens_details"], "thinking_tokens")

    # Anthropic reports cache reads and writes separately from uncached input.
    input_tokens = (uncached_input or 0) + (cache_read or 0) + (cache_creation or 0)
    input_incomplete = uncached_input is None or cache_read is None or cache_creation is None
    if estimate_input is not None and (input_incomplete or input_tokens == 0):
        input_tokens = max(input_tokens, estimate_input())
        input_incomplete = True
    output_tokens = output or 0
    if estimate_output is not None and not output:
        output_tokens = max(estimate_output(), thinking_tokens or 0)
        if output_tokens:
            output = None
    estimated = input_incomplete or output is None
    return Usage(
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        cache_read_tokens=cache_read,
        cache_creation_tokens=cache_creation,
        reasoning_tokens=thinking_tokens,
        estimated=estimated,
        context_tokens_estimated=input_incomplete if estimated else None,
        context_output_tokens_estimated=(output is None) if estimated else None,
        raw_usage=raw,
    )

def _failed_attempt_usage(resp: Any, error: BaseException) -> Usage | None:
    if resp is not None:
        usage = getattr(resp, "usage", None)
    else:
        reported = getattr(error, "usage", None)
        if reported is not None:
            return reported
        body = getattr(error, "body", None)
        usage = body.get("usage") if isinstance(body, dict) else None
    if usage is None:
        return None
    parsed = _parse_usage(usage)
    if any(_optional_usage_int(parsed.raw_usage, key) is not None for key in _USAGE_COUNTERS):
        return parsed
    return None

def convert_to_anthropic_messages(messages: list[dict]) -> tuple[list[str], list[dict]]:
    """Convert OpenAI-format message history to Anthropic format.

    Returns (system_parts, anthropic_messages).

    Key conversions:
    - role="system"/"developer" → extracted to Anthropic's top-level system param
    - role="assistant" with tool_calls → assistant with tool_use content blocks
    - role="tool" → role="user" with tool_result content blocks (merged if consecutive)
    """
    system_parts: list[str] = []
    anthropic_messages: list[dict] = []

    for message_index, message in enumerate(messages):
        role = message.get("role", "")

        if role in {"system", "developer"}:
            content = message.get("content", "")
            blocks = _normalize_openai_content(
                content,
                message_index=message_index,
                role=role,
            )
            if message.get("compacted"):
                # A compaction record is chronological conversation context, not a
                # global instruction. Keep it at its original position instead of
                # hoisting it into Anthropic's top-level system field.
                anthropic_messages.append(
                    {
                        "role": "user",
                        "content": content if isinstance(content, str) else blocks,
                    }
                )
            else:
                system_parts.append("".join(block["text"] for block in blocks))
        elif role == "user":
            content = message.get("content", "")
            normalized = (
                content
                if isinstance(content, str)
                else _normalize_openai_content(
                    content,
                    message_index=message_index,
                    role=role,
                )
            )
            anthropic_messages.append({"role": "user", "content": normalized})
        elif role == "assistant":
            content_blocks = _convert_assistant_content(message, message_index=message_index)
            if content_blocks:
                anthropic_messages.append({"role": "assistant", "content": content_blocks})
        elif role == "tool":
            _append_tool_result(anthropic_messages, message)
        else:
            raise ValueError(f"message {message_index} has unsupported role {role!r}")

    return system_parts, anthropic_messages

def _normalize_openai_content(
    content: Any,
    *,
    message_index: int,
    role: str,
) -> list[dict[str, str]]:
    if isinstance(content, str):
        return [{"type": "text", "text": content}] if content else []
    if not isinstance(content, list):
        raise ValueError(
            f"message {message_index} ({role}) content must be text or a content block list"
        )

    normalized: list[dict[str, str]] = []
    for block_index, block in enumerate(content):
        if not isinstance(block, dict):
            raise ValueError(
                f"message {message_index} ({role}) content block {block_index} must be an object"
            )
        block_type = block.get("type")
        if block_type not in {"text", "input_text"}:
            raise ValueError(
                f"message {message_index} ({role}) unsupported content block type: {block_type}"
            )
        text = block.get("text")
        if not isinstance(text, str):
            raise ValueError(
                f"message {message_index} ({role}) content block {block_index} requires text"
            )
        normalized.append({"type": "text", "text": text})
    return normalized

def _convert_assistant_content(message: dict, *, message_index: int) -> list[dict]:
    """Build Anthropic content blocks (text + tool_use) from an assistant message."""
    provider_state = message.get("provider_state")
    if isinstance(provider_state, dict):
        provider_content = provider_state.get("anthropic_content")
        if isinstance(provider_content, list):
            return copy.deepcopy(provider_content)
    content = message.get("content")
    content_blocks: list[dict] = _normalize_openai_content(
        "" if content is None else content,
        message_index=message_index,
        role="assistant",
    )
    for tool_call in message.get("tool_calls") or []:
        content_blocks.append(_convert_tool_call(tool_call, message_index=message_index))
    return content_blocks

def _convert_tool_call(tool_call: dict, *, message_index: int) -> dict:
    """Convert one OpenAI tool call to an Anthropic tool_use block."""
    func = tool_call["function"]
    name = func["name"]
    call_id = tool_call["id"]
    arguments = func.get("arguments")
    location = f"message {message_index} (assistant) tool {name} ({call_id})"
    if isinstance(arguments, str):
        try:
            tool_input = json.loads(arguments)
        except json.JSONDecodeError as exc:
            raise ValueError(f"{location} has invalid JSON arguments: {exc.msg}") from exc
    elif isinstance(arguments, dict):
        tool_input = copy.deepcopy(arguments)
    else:
        raise ValueError(f"{location} arguments must be JSON text or an object")
    if not isinstance(tool_input, dict):
        raise ValueError(f"{location} arguments must decode to a JSON object")
    return {
        "type": "tool_use",
        "id": call_id,
        "name": name,
        "input": tool_input,
    }

def _append_tool_result(anthropic_messages: list[dict], message: dict) -> None:
    """Append a tool result, merging consecutive results into one user message."""
    tool_result_block = {
        "type": "tool_result",
        "tool_use_id": message.get("tool_call_id", ""),
        "content": message.get("content", ""),
    }
    last = anthropic_messages[-1] if anthropic_messages else None
    if last is not None and last["role"] == "user" and isinstance(last["content"], list):
        last["content"].append(tool_result_block)
    else:
        anthropic_messages.append({"role": "user", "content": [tool_result_block]})
