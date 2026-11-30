"""Usage projection for the OpenAI Responses transport."""

from __future__ import annotations

from typing import Any

from opencollab.adapters.llm._attempt_usage import (  # noqa: F401 - compatibility re-export
    _combine_attempt_usage as _combine_responses_usage,
)
from opencollab.adapters.llm._attempt_usage import _optional_usage_int
from opencollab.adapters.llm.types import (
    Usage,
    estimate_messages_tokens,
    estimate_tokens,
    usage_to_dict,
)


def _reported_token_counts(
    raw: dict[str, Any], *, zero_is_missing: bool = False,
) -> tuple[int | None, int | None, int | None]:
    input_tokens = _optional_usage_int(raw, "input_tokens")
    output_tokens = _optional_usage_int(raw, "output_tokens")
    total = _optional_usage_int(raw, "total_tokens")
    invalid_split = (
        (input_tokens is None and raw.get("input_tokens") is not None)
        or (output_tokens is None and raw.get("output_tokens") is not None)
    )
    if zero_is_missing:
        input_tokens, output_tokens, total = input_tokens or None, output_tokens or None, total or None
    if invalid_split or total is None or total < (input_tokens or 0) + (output_tokens or 0):
        return input_tokens, output_tokens, None
    if input_tokens is None and output_tokens is not None:
        input_tokens = total - output_tokens
    elif output_tokens is None and input_tokens is not None:
        output_tokens = total - input_tokens
    return input_tokens, output_tokens, total

def _reported_responses_usage(response: Any) -> Usage | None:
    """Retain only counters actually returned by a failed attempt."""
    raw = usage_to_dict(getattr(response, "usage", None))
    input_tokens, output_tokens, total = _reported_token_counts(raw)
    if input_tokens is None and output_tokens is None and total is None:
        return None
    input_details = raw.get("input_tokens_details") or {}
    output_details = raw.get("output_tokens_details") or {}
    cache_creation = _optional_usage_int(input_details, "cache_write_tokens")
    if cache_creation is None:
        cache_creation = _optional_usage_int(raw, "cache_write_tokens")
    unallocated = max(0, (total or 0) - (input_tokens or 0) - (output_tokens or 0))
    return Usage(
        input_tokens=input_tokens or 0,
        output_tokens=output_tokens or 0,
        unallocated_tokens=unallocated,
        context_tokens_estimated=(input_tokens is None or output_tokens is None) if unallocated else None,
        cache_read_tokens=_optional_usage_int(input_details, "cached_tokens"),
        cache_creation_tokens=cache_creation,
        reasoning_tokens=_optional_usage_int(output_details, "reasoning_tokens"),
        estimated=input_tokens is None or output_tokens is None or bool(unallocated),
        raw_usage=raw,
    )

def parse_responses_usage(
    response: Any,
    messages: list[dict[str, Any]],
    content: str | None,
    tool_calls: list[dict[str, Any]],
    tools: list[dict[str, Any]] | None = None,
    *,
    reasoning: str | None = None,
) -> Usage:
    """Build normalized usage while retaining provider-native counters.

    ``input_tokens`` is estimated when a Responses endpoint omits its usage
    counters.  The request's registered tool schemas are part of that input,
    so callers must pass the provider-shaped tool list through to the
    estimator as well as the conversational messages.
    """
    raw = usage_to_dict(getattr(response, "usage", None))
    input_tokens, output_tokens, total = _reported_token_counts(raw, zero_is_missing=True)
    total_only = total is not None and input_tokens is None and output_tokens is None
    unallocated = max(0, (total or 0) - (input_tokens or 0) - (output_tokens or 0))
    input_details = raw.get("input_tokens_details") or {}
    output_details = raw.get("output_tokens_details") or {}
    cache_creation_tokens = _optional_usage_int(input_details, "cache_write_tokens")
    if cache_creation_tokens is None:
        cache_creation_tokens = _optional_usage_int(raw, "cache_write_tokens")
    estimated = input_tokens is None or output_tokens is None or bool(unallocated)
    if input_tokens is None:
        input_tokens = estimate_messages_tokens(
            messages,
            tools,
            prefer_response_items=True,
        )
    if output_tokens is None:
        text = (reasoning or "") + (content or "")
        for call in tool_calls:
            function = call["function"]
            text += str(function.get("name") or "") + str(function.get("arguments") or "")
        output_tokens = estimate_tokens(text) if text else 0
    return Usage(
        input_tokens=0 if total_only else input_tokens,
        output_tokens=0 if total_only else output_tokens,
        unallocated_tokens=unallocated,
        context_tokens=input_tokens if total_only else None,
        context_output_tokens=output_tokens if total_only else None,
        context_tokens_estimated=total_only if unallocated else None,
        cache_read_tokens=_optional_usage_int(input_details, "cached_tokens"),
        cache_creation_tokens=cache_creation_tokens,
        reasoning_tokens=_optional_usage_int(output_details, "reasoning_tokens"),
        estimated=estimated,
        raw_usage=raw,
    )

__all__ = ["parse_responses_usage"]
