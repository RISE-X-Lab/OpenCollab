"""Non-streaming response parsing tests for the Responses adapter."""

import pytest

from opencollab.adapters.llm.responses_provider import (
    ResponsesProtocolError,
    _responses_tools,
    complete_responses,
    parse_responses_response,
)
from opencollab.adapters.llm.types import estimate_messages_tokens
from tests.support.responses_provider_test_support import completed_response, message_item, ns


def test_non_streaming_text_and_missing_usage_are_supported():
    response = completed_response(output=[message_item("done")])
    parsed = parse_responses_response(
        response,
        [{"role": "user", "content": "work"}],
        expected_model="gpt-fake",
    )
    assert parsed.content == "done"
    assert parsed.usage.estimated is False

    response.usage = None
    estimated = parse_responses_response(
        response,
        [{"role": "user", "content": "work"}],
        expected_model="gpt-fake",
    )
    assert estimated.usage.estimated is True
    assert estimated.usage.cache_read_tokens is None
    assert estimated.usage.reasoning_tokens is None

@pytest.mark.asyncio
async def test_missing_usage_estimate_includes_responses_tool_schemas():
    messages = [{"role": "user", "content": "use the tool"}]
    tools = [
        {
            "type": "function",
            "function": {
                "name": "lookup_record",
                "description": "d" * 1_200,
                "parameters": {
                    "type": "object",
                    "properties": {"key": {"type": "string"}},
                },
            },
        }
    ]
    response = completed_response(output=[message_item("done")])
    response.usage = None
    captured: dict[str, object] = {}

    class Responses:
        async def create(self, **kwargs):
            captured.update(kwargs)
            return response

    result = await complete_responses(
        ns(responses=Responses()),
        "gpt-fake",
        messages,
        tools,
        1.0,
        0,
        stream=False,
    )

    converted_tools = _responses_tools(tools)
    assert captured["tools"] == converted_tools
    assert result.usage.input_tokens == estimate_messages_tokens(messages, converted_tools)
    assert result.usage.input_tokens > estimate_messages_tokens(messages)

def test_non_streaming_usage_accepts_top_level_cache_write_fallback():
    response = completed_response(output=[message_item("done")])
    del response.usage.input_tokens_details.cache_write_tokens
    response.usage.cache_write_tokens = 4

    parsed = parse_responses_response(
        response,
        [{"role": "user", "content": "work"}],
        expected_model="gpt-fake",
    )

    assert parsed.usage.cache_creation_tokens == 4

def test_non_streaming_requires_provider_model_identity():
    response = completed_response(output=[message_item("done")], model="")

    with pytest.raises(ResponsesProtocolError, match="missing model identity"):
        parse_responses_response(
            response,
            [{"role": "user", "content": "work"}],
            expected_model="gpt-fake",
        )

@pytest.mark.parametrize("invalid_input", [-1, -0.5])
def test_non_streaming_records_provider_resolved_model_alias_and_estimates_invalid_usage(invalid_input):
    aliased = completed_response(output=[message_item("done")], model="other-model")
    parsed_alias = parse_responses_response(
        aliased,
        [{"role": "user", "content": "work"}],
        expected_model="gpt-fake",
    )
    assert parsed_alias.provider_model == "other-model"

    response = completed_response(output=[message_item("done")])
    response.usage.input_tokens = invalid_input
    response.usage.output_tokens = 0
    response.usage.input_tokens_details.cached_tokens = -4
    parsed = parse_responses_response(
        response,
        [{"role": "user", "content": "work"}],
        expected_model="gpt-fake",
    )
    assert parsed.usage.estimated is True
    assert parsed.usage.input_tokens > 0
    assert parsed.usage.output_tokens > 0
    assert parsed.usage.cache_read_tokens is None
