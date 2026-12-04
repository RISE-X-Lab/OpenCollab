"""Retry policy for transient LLM-provider errors."""

from __future__ import annotations

import asyncio
import contextvars
import math
import random
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from functools import wraps
from typing import Any, ParamSpec, TypeVar

from opencollab.adapters.llm.errors import TransientProviderError, is_context_overflow_error
from opencollab.application._session_run_usage import _save_native_retry_usage
from opencollab.application.ports import ProviderTerminalEventError

# HTTP statuses worth retrying: timeouts, conflicts, rate limits, server errors.
RETRYABLE_STATUS_CODES = {408, 409, 429, 500, 502, 503, 504, 522, 529}

# Transient failure descriptions for statusless errors and gateway responses.
RETRYABLE_MESSAGE_FRAGMENTS = (
    "rate limit",
    "429",
    "timeout",
    "temporarily unavailable",
    "overloaded",
)

# The Anthropic/OpenAI SDKs wrap transport failures in provider-specific
# exception classes (for example ``APIConnectionError``) without attaching an
# HTTP status.  Compatible gateways commonly stringify those exceptions as
# simply ``Connection error``.  Keep the classification narrow: retry known
# transport exception class names and transport-layer message fragments, but
# do not retry an arbitrary application ``ValueError`` that happens to mention
# a connection.
_TRANSIENT_TRANSPORT_CLASS_NAMES = frozenset(
    {
        "apiconnectionerror",
        "apitimeouterror",
        "connecterror",
        "connecttimeout",
        "connectionabortederror",
        "connectionrefusederror",
        "connectionreseterror",
        "brokenpipeerror",
        "pooltimeout",
        "readerror",
        "readtimeout",
        "remoteprotocolerror",
        "sockettimeout",
        "timeouterror",
        "writeerror",
        "writetimeout",
    }
)
_TRANSIENT_TRANSPORT_MESSAGE_FRAGMENTS = (
    "connection error",
    "connection reset",
    "connection refused",
    "connection aborted",
    "broken pipe",
    "server disconnected",
    "remote protocol error",
)

# Gateways may reject a request before an upstream HTTP response exists.
# Restrict their retry hints to statusless provider SDK errors.
_STATUSLESS_PROVIDER_ERROR_CLASS_NAMES = frozenset({"apierror", "openaierror", "anthropicerror"})
_TRANSIENT_GATEWAY_MESSAGE_FRAGMENTS = (
    "concurrency limit",
    "too many concurrent",
    "stream failed",
)

RETRY_JITTER_MAX_SECONDS = 0.25
MAX_RETRY_AFTER_SECONDS = 300.0
MAX_EXPONENTIAL_RETRY_DELAY_SECONDS = 60.0

async def _wait_for_backoff(delay: float, started: float) -> None:
    # A usage checkpoint can settle during the provider's cooldown.
    if await _save_native_retry_usage():
        delay = max(0.0, delay - (time.monotonic() - started))
    await asyncio.sleep(delay)

@dataclass
class RetryTimeBudget:
    """Shared retry-only time allowance for one agent or workflow run."""

    total_seconds: float
    _balance_seconds: float = field(init=False, repr=False)

    def __post_init__(self) -> None:
        if (
            isinstance(self.total_seconds, bool)
            or not math.isfinite(self.total_seconds)
            or self.total_seconds < 0
        ):
            raise ValueError("retry time budget must be a finite non-negative number")
        self._balance_seconds = float(self.total_seconds)

    @property
    def remaining_seconds(self) -> float:
        return max(0.0, self._balance_seconds)

    def consume(self, seconds: float) -> bool:
        """Consume retry time atomically between event-loop suspension points."""
        seconds = max(0.0, seconds)
        fits = seconds <= self._balance_seconds
        # Retain overruns when another caller has reserved a wait it can still cancel.
        self._balance_seconds -= seconds
        return fits

    async def _wait_for_retry(self, delay: float) -> bool:
        if delay > self.remaining_seconds or not self.consume(delay):
            return False
        started = time.monotonic()
        try:
            await _wait_for_backoff(delay, started)
        except BaseException:
            elapsed = max(0.0, time.monotonic() - started)
            self._balance_seconds += max(0.0, delay - elapsed)
            raise
        return True

_P = ParamSpec("_P")
_T = TypeVar("_T")
_NATIVE_RUN_RETRY_BUDGETS: contextvars.ContextVar[dict[int, tuple[RetryTimeBudget, RetryTimeBudget]] | None] = (
    contextvars.ContextVar("native_run_retry_budgets", default=None)
)

def _with_native_retry_budget_scope(operation: Callable[_P, Awaitable[_T]]) -> Callable[_P, Awaitable[_T]]:
    """Give one runtime owner a retry scope inherited by its child tasks."""
    @wraps(operation)
    async def run(*args: _P.args, **kwargs: _P.kwargs) -> _T:
        token = _NATIVE_RUN_RETRY_BUDGETS.set({})
        try:
            return await operation(*args, **kwargs)
        finally:
            _NATIVE_RUN_RETRY_BUDGETS.reset(token)

    return run

def _scoped_native_retry_budget(budget: RetryTimeBudget | None) -> RetryTimeBudget | None:
    scope = _NATIVE_RUN_RETRY_BUDGETS.get()
    if budget is None or scope is None:
        return budget
    key = id(budget)
    entry = scope.get(key)
    if entry is None:
        # Retain the original object so its identity stays unique within this
        # scope even when a temporary native client has already been closed.
        entry = (budget, RetryTimeBudget(budget.total_seconds))
        scope[key] = entry
    return entry[1]

async def with_retry(
    call_factory,
    max_retries: int | None,
    *,
    retry_time_budget: RetryTimeBudget | None = None,
    before_attempt: Callable[[], None] | None = None,
    on_failure: Callable[[BaseException], None] | None = None,
) -> Any:
    """Retry transient provider errors with exponential backoff.

    Prioritizes Retry-After when available (OpenRouter/OpenAI-compatible).
    """
    attempt = 0
    while True:
        if before_attempt is not None:
            before_attempt()
        started = time.monotonic()
        try:
            return await call_factory()
        except BaseException as e:
            elapsed = time.monotonic() - started
            if on_failure is not None:
                on_failure(e)
            if not isinstance(e, Exception) or not is_retryable_error(e):
                raise
            retry_time_available = retry_time_budget is None or retry_time_budget.consume(
                elapsed
            )
            if max_retries is not None and attempt >= max_retries:
                raise
            if not retry_time_available:
                raise

            retry_after = extract_retry_after_seconds(e)
            base = retry_after if retry_after is not None else min(
                2.0 ** min(attempt, 30),
                MAX_EXPONENTIAL_RETRY_DELAY_SECONDS,
            )
            delay = max(0.0, base + random.uniform(0.0, RETRY_JITTER_MAX_SECONDS))
            if retry_time_budget is None:
                await _wait_for_backoff(delay, time.monotonic())
            elif not await retry_time_budget._wait_for_retry(delay):
                raise
            attempt += 1

def _http_status_of(error: BaseException) -> int | None:
    """Read an SDK HTTP status from its direct attribute or response."""
    status = getattr(error, "status_code", None)
    if isinstance(status, int) and not isinstance(status, bool):
        return status
    response = getattr(error, "response", None)
    status = getattr(response, "status_code", None)
    if isinstance(status, int) and not isinstance(status, bool):
        return status
    return None

def is_retryable_error(error: Exception) -> bool:
    # The session handles context overflow by compacting before retry. Exclude
    # it here even when its message contains a transient-error fragment.
    if is_context_overflow_error(error):
        return False

    retryable_hint = False
    current: BaseException | None = error
    seen: set[int] = set()
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        # Status and typed terminal errors take precedence over wrapper text.
        status = _http_status_of(current)
        if status is not None:
            if status in RETRYABLE_STATUS_CODES:
                return True
            if status in {520, 521, 524}:
                message = str(current).lower()
                return any(fragment in message for fragment in RETRYABLE_MESSAGE_FRAGMENTS)
            return False
        if isinstance(current, TransientProviderError):
            return True
        if isinstance(current, ProviderTerminalEventError):
            return False
        class_name = type(current).__name__.lower()
        if class_name in _TRANSIENT_TRANSPORT_CLASS_NAMES:
            retryable_hint = True
        message = str(current).lower()
        if class_name in _STATUSLESS_PROVIDER_ERROR_CLASS_NAMES and any(
            fragment in message for fragment in _TRANSIENT_GATEWAY_MESSAGE_FRAGMENTS
        ):
            retryable_hint = True
        if any(
            fragment in message
            for fragment in _TRANSIENT_TRANSPORT_MESSAGE_FRAGMENTS
        ) and class_name in {
            "apiconnectionerror",
            "apitimeouterror",
            "connecterror",
            "connectionerror",
            "connectionreseterror",
            "remoteprotocolerror",
            "timeouterror",
        }:
            retryable_hint = True
        current = current.__cause__ or current.__context__
    message = str(error).lower()
    return retryable_hint or any(fragment in message for fragment in RETRYABLE_MESSAGE_FRAGMENTS)

def extract_retry_after_seconds(
    error: Exception,
    *,
    now: datetime | None = None,
) -> float | None:
    """Read the provider's retry delay in seconds."""
    response = getattr(error, "response", None)
    headers = getattr(response, "headers", None) if response is not None else None
    if not headers:
        return None

    milliseconds = headers.get("Retry-After-Ms") or headers.get("retry-after-ms")
    if milliseconds is not None:
        try:
            seconds = float(milliseconds) / 1000
        except (TypeError, ValueError, OverflowError):
            pass
        else:
            if math.isfinite(seconds) and seconds >= 0:
                return min(seconds, MAX_RETRY_AFTER_SECONDS)

    value = headers.get("Retry-After") or headers.get("retry-after")
    if value is None:
        return None
    try:
        seconds = float(value)
    except (TypeError, ValueError):
        try:
            retry_at = parsedate_to_datetime(str(value))
        except (TypeError, ValueError, OverflowError):
            return None
        if retry_at.tzinfo is None:
            retry_at = retry_at.replace(tzinfo=timezone.utc)
        reference = now or datetime.now(timezone.utc)
        seconds = (retry_at - reference).total_seconds()
    if not math.isfinite(seconds) or seconds < 0:
        return None
    return min(seconds, MAX_RETRY_AFTER_SECONDS)
