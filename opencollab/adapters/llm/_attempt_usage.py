"""Shared usage projection for completions with provider retries."""

from __future__ import annotations

from typing import Any

from opencollab.adapters.llm.types import Usage


def _optional_usage_int(source: Any, key: str) -> int | None:
    raw = source.get(key) if isinstance(source, dict) else None
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, float) and not raw.is_integer():
        return None
    try:
        value = int(raw)
    except (TypeError, ValueError, OverflowError):
        return None
    return value if value >= 0 else None

def _reported_token_counts(
    raw: dict[str, Any], input_key: str, output_key: str, *, zero_is_missing: bool = False,
) -> tuple[int | None, int | None, int | None]:
    input_tokens = _optional_usage_int(raw, input_key)
    output_tokens = _optional_usage_int(raw, output_key)
    total = _optional_usage_int(raw, "total_tokens")
    invalid_split = (
        (input_tokens is None and raw.get(input_key) is not None)
        or (output_tokens is None and raw.get(output_key) is not None)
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

def _combine_attempt_usage(attempts: list[Usage | None]) -> Usage | None:
    """Sum known attempts and retain omissions in the native usage record."""
    known = [usage for usage in attempts if usage is not None]
    if not known:
        return None
    if len(attempts) == 1:
        return known[0]

    def optional_total(name: str) -> int | None:
        values = [getattr(usage, name) if usage is not None else None for usage in attempts]
        return None if any(value is None for value in values) else sum(values)

    return Usage(
        input_tokens=sum(usage.input_tokens for usage in known),
        output_tokens=sum(usage.output_tokens for usage in known),
        unallocated_tokens=sum(getattr(usage, "unallocated_tokens", 0) for usage in known),
        cache_read_tokens=optional_total("cache_read_tokens"),
        cache_creation_tokens=optional_total("cache_creation_tokens"),
        reasoning_tokens=optional_total("reasoning_tokens"),
        estimated=any(usage is None or usage.estimated for usage in attempts),
        raw_usage={"attempts": [usage.raw_usage if usage is not None else None for usage in attempts]},
        markup_recovered=sum(usage.markup_recovered for usage in known),
        context_tokens=known[-1].context_tokens if known[-1].context_tokens is not None else known[-1].input_tokens,
        context_output_tokens=(known[-1].context_output_tokens
                               if known[-1].context_output_tokens is not None else known[-1].output_tokens),
        context_tokens_estimated=(known[-1].context_tokens_estimated
                                  if known[-1].context_tokens_estimated is not None else known[-1].estimated),
        context_output_tokens_estimated=known[-1].context_output_tokens_estimated,
    )
