"""Reasoning-only Chat loops must never return partial answers or tool calls."""

from __future__ import annotations

import json

import pytest

from opencollab.adapters.llm.client import LLMClient
from opencollab.adapters.llm.errors import ReasoningLoopError
from tests.runtime.test_llm_chat_streaming import MESSAGES, MODEL, USAGE, FakeClient, chunk, usage_chunk

_MARKER = "</thinking>\n"

@pytest.mark.parametrize("field", ["reasoning_content", "reasoning"])
@pytest.mark.parametrize("with_usage", [True, False])
async def test_reasoning_loop_stops_across_chunk_boundaries_without_retry(field, with_usage):
    tail = chunk(delta={"content": "never reached"})
    wire = FakeClient([[
        chunk(delta={field: "analysis\n</thin"}),
        chunk(delta={field: "king>\r\n" + _MARKER}),
        chunk(delta={field: _MARKER}, usage=USAGE if with_usage else None),
        tail, chunk(finish_reason="stop"), usage_chunk(),
    ]])
    async with LLMClient(model=MODEL, api_key=__name__, stream_chat=True, reasoning_marker_limit=3) as client:
        await client._openai.close()
        client._openai = wire
        with pytest.raises(ReasoningLoopError, match="repeated reasoning marker") as caught:
            await client.complete(MESSAGES)
    assert len(wire.calls) == 1
    assert "reasoning_marker_limit" not in wire.calls[0]
    assert wire.streams[0].closed
    assert next(wire.streams[0].events) is tail
    if with_usage:
        assert caught.value.usage.total_tokens == USAGE["total_tokens"]
    else:
        assert getattr(caught.value, "usage", None) is None

@pytest.mark.parametrize("limit", [None, 3])
async def test_marker_guard_preserves_code_json_and_tools(limit):
    text = _MARKER * 4
    args = json.dumps({"text": text})
    reasoning = text if limit is None else (
        _MARKER * 2 + "normal\n" + _MARKER * 2 + "</think>\n" + _MARKER * 2
        + "print(1)\n" * 80 + "[]\n" * 80 + "</div>\n" * 80
    )
    wire = FakeClient([[
        chunk(delta={"reasoning_content": reasoning}),
        chunk(delta={"content": text}),
        chunk(delta={"tool_calls": [{"index": 0, "id": "id", "type": "function",
                                     "function": {"name": "save", "arguments": args}}]}),
        chunk(finish_reason="tool_calls"), usage_chunk(),
    ]])
    async with LLMClient(model=MODEL, api_key=__name__, stream_chat=True, reasoning_marker_limit=limit) as client:
        await client._openai.close()
        client._openai = wire
        result = await client.complete(MESSAGES)
    assert result.reasoning == reasoning
    assert result.content == text
    assert result.tool_calls[0]["function"]["arguments"] == args
    assert result.usage.total_tokens == USAGE["total_tokens"]

async def test_long_split_lines_break_marker_runs():
    script = [
        chunk(delta={"reasoning_content": _MARKER * 2 + "</thinking>"}),
        chunk(delta={"reasoning_content": "x" * 5000}),
        chunk(delta={"reasoning_content": "\n" + _MARKER * 2}),
        chunk(finish_reason="stop"), usage_chunk(),
    ]
    wire = FakeClient([script])
    async with LLMClient(model=MODEL, api_key=__name__, stream_chat=True, reasoning_marker_limit=3) as client:
        await client._openai.close()
        client._openai = wire
        result = await client.complete(MESSAGES)
    assert result.reasoning == _MARKER * 2 + "</thinking>" + "x" * 5000 + "\n" + _MARKER * 2
