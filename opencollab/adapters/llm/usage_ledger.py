"""Append-only API usage ledger for provider calls."""

from __future__ import annotations

import json
import math
import os
import re
import sys
import time
import uuid
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from opencollab.adapters.llm.types import LLMResponse, Usage, model_matches_family

DEFAULT_GLM52_INPUT_USD_PER_MTOK = 1.4
DEFAULT_GLM52_CACHED_INPUT_USD_PER_MTOK = 0.26
DEFAULT_GLM52_OUTPUT_USD_PER_MTOK = 4.4
SECRET_ENV_NAME_PARTS = ("API_KEY", "AUTH_TOKEN", "ACCESS_TOKEN", "CLIENT_TOKEN", "SECRET")
URL_RE = re.compile(r"https?://[^\s'\"<>]+")
SECRET_ASSIGNMENT_RE = re.compile(
    r"(?i)"
    r"(['\"]?(?:api[-_ ]?key|auth[-_ ]?token|access[-_ ]?token|client[-_ ]?token|"
    r"token|secret|password)['\"]?\s*[:=]\s*)"
    r"(?:(['\"])(.*?)\2|([^\s,;'\")\]}]+))"
)

def usage_log_path() -> Path | None:
    raw = os.environ.get("OPENCOLLAB_API_USAGE_LOG")
    if raw is None:
        return None
    stripped = raw.strip()
    if not stripped:
        return None
    return Path(stripped).expanduser()

def _float_env(name: str, default: float) -> float:
    value = os.environ.get(name)
    if value in (None, ""):
        return default
    try:
        rate = float(value)
    except ValueError:
        return default
    return rate if math.isfinite(rate) and rate >= 0 else default

def pricing_for_model(model: str | None) -> dict[str, float | str]:
    glm_pricing = model_matches_family(model, "glm-5.2")
    prefix = "GLM" if glm_pricing else "OPENCOLLAB"
    input_price = _float_env(
        f"{prefix}_INPUT_USD_PER_MTOK", DEFAULT_GLM52_INPUT_USD_PER_MTOK if glm_pricing else 0.0
    )
    return {
        "mode": "glm-5.2-default" if glm_pricing else "unset",
        "input_usd_per_mtok": input_price,
        "cached_input_usd_per_mtok": _float_env(
            f"{prefix}_CACHED_INPUT_USD_PER_MTOK", DEFAULT_GLM52_CACHED_INPUT_USD_PER_MTOK if glm_pricing else 0.0
        ),
        "cache_creation_usd_per_mtok": _float_env(
            f"{prefix}_CACHE_CREATION_USD_PER_MTOK",
            input_price,
        ),
        "output_usd_per_mtok": _float_env(
            f"{prefix}_OUTPUT_USD_PER_MTOK", DEFAULT_GLM52_OUTPUT_USD_PER_MTOK if glm_pricing else 0.0
        ),
    }

def usage_cost_usd(usage: Usage, model: str | None) -> float | None:
    if getattr(usage, "unallocated_tokens", 0):
        return None
    pricing = pricing_for_model(model)
    raw_cached = getattr(usage, "cache_read_tokens", 0)
    raw_cache_creation = getattr(usage, "cache_creation_tokens", 0)
    if raw_cached is None:
        return None
    cached = max(int(raw_cached), 0)
    input_price = float(pricing["input_usd_per_mtok"])
    cached_price = float(pricing["cached_input_usd_per_mtok"])
    cache_creation_price = float(pricing["cache_creation_usd_per_mtok"])
    output_price = float(pricing["output_usd_per_mtok"])
    if raw_cache_creation is None:
        if cache_creation_price != input_price:
            return None
        # Equal rates price all non-read input without needing its cache-write split.
        input_cost = max(int(usage.input_tokens or 0) - cached, 0) / 1_000_000 * input_price
    else:
        cache_creation = max(int(raw_cache_creation), 0)
        uncached_input = max(int(usage.input_tokens or 0) - cached - cache_creation, 0)
        input_cost = (
            uncached_input / 1_000_000 * input_price
            + cache_creation / 1_000_000 * cache_creation_price
        )
    return (
        input_cost
        + cached / 1_000_000 * cached_price
        + int(usage.output_tokens or 0) / 1_000_000 * output_price
    )

def _safe_base_url(base_url: str | None) -> dict[str, str | None]:
    if not base_url:
        return {"base_url": None, "base_url_host": None}
    parsed = urlparse(base_url)
    if parsed.scheme and parsed.hostname:
        host = parsed.hostname
        if ":" in host and not host.startswith("["):
            host = f"[{host}]"
        try:
            port = parsed.port
        except ValueError:
            port = None
        host_with_port = f"{host}:{port}" if port is not None else host
        safe = f"{parsed.scheme}://{host_with_port}"
        return {"base_url": safe, "base_url_host": host_with_port}
    return {"base_url": "(unparsed)", "base_url_host": None}

def _redact_secrets(text: str) -> str:
    redacted = URL_RE.sub(lambda match: str(_safe_base_url(match.group(0))["base_url"]), text)
    for name, value in list(os.environ.items()):
        if not value or len(value) < 8:
            continue
        upper = name.upper()
        if any(part in upper for part in SECRET_ENV_NAME_PARTS):
            redacted = redacted.replace(value, "[redacted]")
    redacted = re.sub(
        r"(?i)(bearer\s+)[a-z0-9._~+/=-]{8,}",
        r"\1[redacted]",
        redacted,
    )
    redacted = re.sub(
        r"(?i)((?:api[-_ ]?key|auth[-_ ]?token|access[-_ ]?token)\s*[:=]\s*)\S+",
        r"\1[redacted]",
        redacted,
    )
    redacted = SECRET_ASSIGNMENT_RE.sub(_redact_secret_assignment, redacted)
    return redacted

def _redact_secret_assignment(match: re.Match[str]) -> str:
    prefix = match.group(1)
    quote = match.group(2)
    if quote:
        return f"{prefix}{quote}[redacted]{quote}"
    return f"{prefix}[redacted]"

def _usage_payload(usage: Usage, model: str | None) -> dict[str, Any]:
    raw_cached = getattr(usage, "cache_read_tokens", 0)
    raw_cache_creation = getattr(usage, "cache_creation_tokens", 0)
    cached = None if raw_cached is None else max(int(raw_cached), 0)
    cache_creation = (
        None if raw_cache_creation is None else max(int(raw_cache_creation), 0)
    )
    input_tokens = int(usage.input_tokens or 0)
    payload: dict[str, Any] = {
        "input_tokens": input_tokens,
        "uncached_input_tokens": (
            max(input_tokens - cached - cache_creation, 0)
            if cached is not None and cache_creation is not None
            else None
        ),
        "cached_input_tokens": cached,
        "cache_creation_tokens": cache_creation,
        "reasoning_tokens": getattr(usage, "reasoning_tokens", None),
        "output_tokens": int(usage.output_tokens or 0),
        "total_tokens": int(usage.total_tokens or 0),
        "estimated": bool(getattr(usage, "estimated", False)),
        "cost_usd": usage_cost_usd(usage, model),
        "pricing": pricing_for_model(model),
    }
    unallocated = getattr(usage, "unallocated_tokens", 0)
    if unallocated:
        payload["unallocated_tokens"] = unallocated
    raw_usage = getattr(usage, "raw_usage", None)
    if raw_usage:
        payload["raw_usage"] = raw_usage
    return payload

def build_usage_record(
    *,
    provider: str | None,
    model: str | None,
    wire_protocol: str | None = None,
    reasoning_effort: str | None = None,
    base_url: str | None,
    latency_s: float,
    status: str,
    response: LLMResponse | None = None,
    error: BaseException | None = None,
    transport_timing: dict[str, Any] | None = None,
) -> dict[str, Any]:
    usage = response.usage if response is not None else getattr(error, "usage", None)
    if usage is None:
        usage = Usage(estimated=error is not None, cache_read_tokens=None, cache_creation_tokens=None)
    record: dict[str, Any] = {
        "schema": "opencollab.api_usage.v1",
        "timestamp": time.time(),
        "request_id": str(uuid.uuid4()),
        "status": status,
        "provider": provider,
        "model": model,
        "wire_protocol": wire_protocol,
        "reasoning_effort": reasoning_effort,
        "latency_s": round(latency_s, 4),
        "pid": os.getpid(),
        "cwd": os.getcwd(),
        "argv0": Path(sys.argv[0]).name if sys.argv else None,
        "run_id": os.environ.get("OPENCOLLAB_RUN_ID") or os.environ.get("OPENCOLLAB_USAGE_RUN_ID"),
        "label": os.environ.get("OPENCOLLAB_USAGE_LABEL"),
        **_safe_base_url(base_url),
        "usage": _usage_payload(usage, model),
    }
    # Retain the fields above for readers of existing batch records.
    if transport_timing is not None:
        record["transport_timing"] = transport_timing
    if response is not None:
        record["finish_reason"] = response.finish_reason
    if error is not None:
        record["error"] = {
            "type": type(error).__name__,
            "message": _redact_secrets(str(error))[:1000],
        }
    return record

def append_usage_record(record: dict[str, Any], path: Path | None = None) -> None:
    target = path if path is not None else usage_log_path()
    if target is None:
        return
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        with target.open("a", encoding="utf-8") as f:
            f.write(json.dumps(record, ensure_ascii=False, default=str) + "\n")
    except Exception:
        return

def record_api_usage(
    *,
    provider: str | None,
    model: str | None,
    wire_protocol: str | None = None,
    reasoning_effort: str | None = None,
    base_url: str | None,
    latency_s: float,
    status: str,
    response: LLMResponse | None = None,
    error: BaseException | None = None,
    transport_timing: dict[str, Any] | None = None,
) -> None:
    try:
        append_usage_record(
            build_usage_record(
                provider=provider,
                model=model,
                wire_protocol=wire_protocol,
                reasoning_effort=reasoning_effort,
                base_url=base_url,
                latency_s=latency_s,
                status=status,
                response=response,
                error=error,
                transport_timing=transport_timing,
            )
        )
    except Exception:
        return

__all__ = [
    "append_usage_record",
    "build_usage_record",
    "pricing_for_model",
    "record_api_usage",
    "usage_cost_usd",
    "usage_log_path",
]
