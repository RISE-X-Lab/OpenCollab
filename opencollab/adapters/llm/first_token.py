"""Per-attempt transport timing for the first protocol event.

The legacy ``ttft_s`` and ``first_token_at`` fields measure arrival of the first
Chat chunk or Responses event, including role-only and response.created events.
``ttft_semantics`` identifies that measurement explicitly. Generated text can
arrive later, so subtracting this value from latency does not measure decoding.
The outer latency includes retries and backoff; these clocks cover the last
attempt. Non-streamed requests and streams without an event carry distinct
unavailable reasons.
"""

from __future__ import annotations

import re
import time
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Any

NOT_STREAMED = "response_not_streamed"

NO_ATTEMPT = "no_provider_attempt_started"

CHAT_STREAM = "chat_stream_first_chunk"
RESPONSES_STREAM = "responses_stream_first_event"

# Keys emitted by ``snapshot`` and consumed by timing readers.
TRANSPORT_TIMING_KEYS: tuple[str, ...] = (
    "ttft_s",
    "ttft_measured",
    "ttft_unavailable_reason",
    "ttft_source",
    "ttft_semantics",
    "streamed",
    "request_started_at",
    "first_token_at",
    "attempt_s",
    "attempts",
    "request_id",
    "failed_attempts",
)

@dataclass
class FirstTokenTimer:
    """Timing for one ``LLMClient.complete``, rewritten by each attempt."""

    attempts: int = 0
    streamed: bool | None = None
    unavailable_reason: str | None = None
    source: str | None = None
    _started_monotonic: float | None = None
    _started_wall: float | None = None
    _first_token_monotonic: float | None = None
    _first_token_wall: float | None = None

    request_id: str | None = None
    failed_attempts: list[dict[str, Any]] = field(default_factory=list)

    def begin_attempt(self, *, streamed: bool, unavailable_reason: str | None) -> None:
        """One provider request is about to go out; forget the previous one.

        A retried call must not inherit the first-token time of the attempt that
        broke: that number would describe a response nobody received.
        """
        self.attempts += 1
        self.request_id = None
        self.streamed = streamed
        self.unavailable_reason = unavailable_reason
        self.source = None
        self._first_token_monotonic = None
        self._first_token_wall = None
        self._started_monotonic = time.monotonic()
        self._started_wall = time.time()

    def mark_first_token(self, source: str) -> None:
        """The first chunk of the current attempt landed. Later ones are not it."""
        if self._first_token_monotonic is not None:
            return
        self._first_token_monotonic = time.monotonic()
        self._first_token_wall = time.time()
        self.source = source

    def snapshot(self) -> dict[str, Any]:
        """The record for the attempt that produced the returned result."""
        ttft: float | None = None
        if self._started_monotonic is not None and self._first_token_monotonic is not None:
            ttft = round(max(self._first_token_monotonic - self._started_monotonic, 0.0), 4)
        attempt_s: float | None = None
        if self._started_monotonic is not None:
            attempt_s = round(max(time.monotonic() - self._started_monotonic, 0.0), 4)
        if ttft is not None:
            reason = None
        elif self.attempts == 0:
            reason = NO_ATTEMPT
        else:
            reason = self.unavailable_reason or ("stream_received_no_events" if self.streamed else NOT_STREAMED)
        return {
            "ttft_s": ttft,
            "ttft_measured": ttft is not None,
            "ttft_unavailable_reason": reason,
            "ttft_source": self.source,
            "ttft_semantics": "first_protocol_event",
            "streamed": self.streamed,
            "request_started_at": (
                round(self._started_wall, 6) if self._started_wall is not None else None
            ),
            "first_token_at": (
                round(self._first_token_wall, 6) if self._first_token_wall is not None else None
            ),
            "attempt_s": attempt_s,
            "attempts": self.attempts,
            "request_id": self.request_id,
            "failed_attempts": list(self.failed_attempts),
        }

_CURRENT: ContextVar[FirstTokenTimer | None] = ContextVar(
    "opencollab_llm_first_token_timer", default=None
)

@contextmanager
def recording() -> Iterator[FirstTokenTimer]:
    """Install a timer for one completion and take it back down afterwards."""
    timer = FirstTokenTimer()
    token = _CURRENT.set(timer)
    try:
        yield timer
    finally:
        _CURRENT.reset(token)

def begin_attempt(*, streamed: bool, unavailable_reason: str | None = None) -> None:
    """Stamp the moment one provider request goes out. No-op outside a call."""
    timer = _CURRENT.get()
    if timer is not None:
        timer.begin_attempt(streamed=streamed, unavailable_reason=unavailable_reason)

def mark_request_id(result: Any) -> None:
    """Read only the SDK request identifier or its HTTP header."""
    timer = _CURRENT.get()
    if timer is None:
        return
    value = getattr(result, "_request_id", None) or getattr(result, "request_id", None)
    if not value:
        headers = getattr(getattr(result, "response", None), "headers", None)
        if headers:
            value = headers.get("x-request-id") or headers.get("request-id")
    if isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9._:/+-]{1,200}", value):
        timer.request_id = value

def record_failure(
    error: BaseException, elapsed: float, status: int | None, decision: str, backoff: float = 0.0,
) -> None:
    """Keep retry decisions without copying exception messages or response bodies."""
    timer = _CURRENT.get()
    if timer is None:
        return
    mark_request_id(error)
    timer.failed_attempts.append({
        "attempt": timer.attempts,
        "elapsed_s": round(elapsed, 4),
        "error_type": type(error).__name__,
        "status_code": status,
        "request_id": timer.request_id,
        "decision": decision,
        "planned_backoff_s": round(backoff, 4),
    })

def mark_first_token(source: str) -> None:
    """Stamp the arrival of the current attempt's first chunk or event."""
    timer = _CURRENT.get()
    if timer is not None:
        timer.mark_first_token(source)

__all__ = [
    "CHAT_STREAM",
    "NOT_STREAMED",
    "NO_ATTEMPT",
    "RESPONSES_STREAM",
    "TRANSPORT_TIMING_KEYS",
    "FirstTokenTimer",
    "begin_attempt",
    "mark_first_token",
    "mark_request_id",
    "record_failure",
    "recording",
]
