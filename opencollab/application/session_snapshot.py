"""Validation helpers for restoring and serializing session snapshots."""

from __future__ import annotations

import copy
import math
from typing import Any

from opencollab.application._anthropic_history import _anchor_key, _anthropic_source_changed, _rebase_anthropic_history
from opencollab.application.shaping.pipeline import _group_spans
from opencollab.domain.pending import PendingRow, RowKind, RowStatus
from opencollab.domain.session import SessionPhase, SessionState, same_snapshot_value

# Translate legacy terminals and the removed enqueue phase so old snapshots
# retain their disposition instead of falling back to IDLE.
_LEGACY_TERMINAL_PHASES = frozenset(
    {"cancelled", "budget_exceeded", "step_limit_exceeded", "context_overflow"}
)

def _serialize_anthropic_history(state: SessionState) -> dict | None:
    history = state.anthropic_history
    if history is None:
        return None
    source = state.messages
    count = history["source_count"]
    view = history["messages"]
    snipped = history.get("snipped_exchanges", [])
    if _anthropic_source_changed(state):
        # Retire the stale projection before restore binds it to the new transcript.
        view, retained = _rebase_anthropic_history(state)
        snipped = sorted(retained)
        count = len(source)

    # Aligned and suffix-aligned entries can reuse the persisted transcript.
    stored: list[dict | int] = []
    suffix_offset = count - len(view)
    for index, message in enumerate(view):
        for source_index in (index, index + suffix_offset):
            if 0 <= source_index < count and same_snapshot_value(message, source[source_index]):
                stored.append(source_index)
                break
        else:
            stored.append(message)
    result = {"messages": stored, "source_count": count, "tools": history["tools"]}
    if snipped:
        result["snipped_exchanges"] = snipped
    return result

def decode_anthropic_history(value: object, messages: list[dict]) -> dict | None:
    """Resolve native history references without copying nested messages."""
    if not isinstance(value, dict):
        return None
    count = value.get("source_count")
    view = value.get("messages")
    tools = value.get("tools")
    source = value.get("source_messages")
    if (
        isinstance(count, bool) or not isinstance(count, int) or count < 0
        or not isinstance(view, list)
        or (tools is not None and (not isinstance(tools, list) or not all(isinstance(tool, dict) for tool in tools)))
    ):
        return None
    if source is None:
        if count > len(messages):
            return None
        source = messages[:count]
        # References use runtime messages. Snapshot timestamps are separate metadata.
        for index, message in enumerate(source):
            if "timestamp" in message:
                source[index] = {key: item for key, item in message.items() if key != "timestamp"}
    elif (
        not isinstance(source, list) or len(source) != count
        or not all(isinstance(message, dict) for message in source)
    ):
        return None
    restored_view = []
    for message in view:
        if isinstance(message, dict):
            restored_view.append(message)
        elif type(message) is int and 0 <= message < len(source):
            restored_view.append(source[message])
        else:
            return None
    result = {"messages": restored_view, "source_count": count, "tools": tools, "source_messages": source}
    if "snipped_exchanges" in value:
        snipped = value["snipped_exchanges"]
        if not isinstance(snipped, list) or any(type(start) is not int for start in snipped):
            return None
        exchange_starts = {
            start for start, stop in _group_spans(source) if _anchor_key(source[start:stop])[0] == "exchange"
        }
        if not exchange_starts.issuperset(snipped):
            return None
        result["snipped_exchanges"] = snipped
    return result

def _restore_anthropic_history(value: object, messages: list[dict]) -> dict | None:
    return copy.deepcopy(decode_anthropic_history(value, messages))

def _serialize_history_summary(state: SessionState) -> dict | None:
    if state.history_summary is None:
        return None
    segment, summary = state.history_summary
    source = state.messages
    # Reuse transcript rows for unchanged input and store only the shaped differences.
    start = next((index for index, row in enumerate(source) if same_snapshot_value(row, segment[0])), 0)
    rows = [
        index if index < len(source) and same_snapshot_value(row, source[index]) else row
        for index, row in enumerate(segment, start)
    ]
    return {"segment": rows, "summary": summary}

def _restore_history_summary(value: object, messages: list[dict]) -> tuple[list[dict], str] | None:
    if not isinstance(value, dict):
        return None
    rows, summary = value.get("segment"), value.get("summary")
    if not isinstance(rows, list) or not rows or not isinstance(summary, str) or not summary:
        return None
    segment = []
    for row in rows:
        if type(row) is int and 0 <= row < len(messages):
            segment.append(messages[row])
        elif isinstance(row, dict):
            segment.append(row)
        else:
            return None
    return copy.deepcopy(segment), summary

def _restore_phase(raw: object) -> SessionPhase:
    value = str(raw)
    if value in _LEGACY_TERMINAL_PHASES:
        return SessionPhase.STOPPED
    if value == "scheduled":  # pre-collapse enqueue phase, now folded into IDLE
        return SessionPhase.IDLE
    try:
        return SessionPhase(value)
    except ValueError:
        return SessionPhase.IDLE

def _restore_queued_external_user_turn(
    value: object, messages: list[dict[str, Any]]
) -> dict[str, Any] | None:
    """Validate a queued external turn against the restored transcript."""
    if not isinstance(value, dict) or value.get("status") != "queued":
        return None
    content = value.get("content")
    turn_id = value.get("turn_id")
    index = value.get("message_index")
    if not isinstance(content, str) or not isinstance(turn_id, str) or not turn_id:
        return None
    turn = {"turn_id": turn_id, "status": "queued", "content": content}
    if index is None:
        return turn
    if isinstance(index, bool) or not isinstance(index, int) or not 0 <= index < len(messages):
        return None
    message = messages[index]
    if message.get("role") != "user" or message.get("content") != content:
        return None
    return {**turn, "message_index": index}

def _restore_active_turn_start(
    value: object, messages: list[dict[str, Any]]
) -> int | None:
    """Return a valid suspended-turn answer boundary, else leave it unknown."""
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value if 0 <= value <= len(messages) else None

def _snapshot_nonnegative_int(value: object) -> int:
    try:
        return max(0, int(value))
    except (TypeError, ValueError, OverflowError):
        return 0

def _snapshot_nonnegative_float(value: object) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        parsed = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return parsed if math.isfinite(parsed) and parsed >= 0 else None

def _snapshot_int(value: object, *, default: int) -> int:
    try:
        return int(value)
    except (TypeError, ValueError, OverflowError):
        return default

def _serialize_pending_row(row: PendingRow) -> dict[str, object]:
    return {
        "tool_call_id": row.tool_call_id,
        "kind": row.kind.value,
        "order": row.order,
        "ref": row.ref,
        "status": row.status.value,
        "result": row.result,
        "error": row.error,
        "started_at": row.started_at,
        "finished_at": row.finished_at,
    }

def _restore_pending_row(value: object) -> PendingRow | None:
    if not isinstance(value, dict):
        return None
    try:
        tool_call_id = str(value["tool_call_id"])
        kind = RowKind(str(value["kind"]))
        status = RowStatus(str(value.get("status", RowStatus.PENDING.value)))
        order = int(value["order"])
    except (KeyError, TypeError, ValueError, OverflowError):
        return None
    result = value.get("result")
    error = value.get("error")
    finished_at = value.get("finished_at")
    if status is RowStatus.PENDING:
        status = RowStatus.FAILED
        error = "deferred child interrupted by session restore"
        result = error
        finished_at = None
    return PendingRow(
        tool_call_id=tool_call_id,
        kind=kind,
        order=order,
        ref=value.get("ref"),
        status=status,
        result=str(result) if result is not None else None,
        error=str(error) if error is not None else None,
        started_at=value.get("started_at"),
        finished_at=finished_at,
    )
