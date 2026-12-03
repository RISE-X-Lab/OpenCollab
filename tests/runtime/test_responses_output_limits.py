"""Provider output limits preserve terminal status and reported consumption."""

import asyncio
import json

import pytest

from opencollab import OpenCollab
from opencollab.adapters.llm.responses_provider import _consume_stream, _parse_stream
from opencollab.adapters.tools.fs import FileReadTool
from opencollab.bootstrap import build_session, load_session
from opencollab.domain.agent import Agent
from opencollab.domain.session import SessionPhase
from tests.support.environment_test_support import local_environment_factory as local_environment_factory
from tests.support.provider_sdk_http import http_response, install_sdk_transport
from tests.support.responses_provider_test_support import (
    FakeStream,
    completed_response,
    function_item,
    message_item,
    ns,
)


@pytest.mark.parametrize("streamed, emit_done", [(False, False), (True, False), (True, True)])
@pytest.mark.asyncio
async def test_output_limit_keeps_usage_without_executing_partial_tool(local_environment_factory, streamed, emit_done):
    from opencollab.adapters.llm.responses_provider import parse_responses_response
    from tests.support.session_characterization_test_support import FakeAgent, FakeLLMClient

    item = {**function_item("partial", "file_write", '{"path":'), "status": "incomplete"}
    response = completed_response(
        status="incomplete", incomplete_details={"reason": "max_output_tokens"}, output=[item],
    )
    messages = [{"role": "user", "content": "write the file"}]
    if streamed:
        events = [ns(type="response.function_call_arguments.delta", output_index=0, delta=item["arguments"])]
        if emit_done:
            events.append(ns(type="response.output_item.done", output_index=0, item=item))
        events.append(ns(type="response.incomplete", response=response))
        state = await _consume_stream(FakeStream(events), 1, 1)
        parsed = _parse_stream(state, messages, "gpt-fake")
    else:
        parsed = parse_responses_response(response, messages, expected_model="gpt-fake")
    assert parsed.finish_reason == "max_tokens"
    assert parsed.tool_calls == []
    assert parsed.provider_items == []
    assert parsed.usage.total_tokens == 150
    assert parsed.usage.estimated is False
    session = build_session(env=local_environment_factory(), agent=FakeAgent(), llm=FakeLLMClient([parsed]))
    await session.run_loop()
    assert session.phase is SessionPhase.STOPPED
    assert session.used_tokens == 150
    assert not any(message.get("tool_calls") for message in session.messages)

@pytest.mark.parametrize("encrypted", [None, "opaque encrypted reasoning"])
@pytest.mark.asyncio
async def test_hidden_reasoning_output_limit_returns_once_with_reported_usage(local_environment_factory, encrypted):
    from opencollab.adapters.llm.responses_provider import complete_responses
    from tests.support.session_characterization_test_support import FakeAgent, FakeLLMClient

    item = {"type": "reasoning", "id": "rs_hidden", "summary": []}
    if encrypted is not None:
        item["encrypted_content"] = encrypted
    response = completed_response(
        status="incomplete", incomplete_details={"reason": "max_output_tokens"}, output=[item],
    )

    class Responses:
        calls = 0

        async def create(self, **kwargs):
            self.calls += 1
            return response

    wire = Responses()
    parsed = await complete_responses(
        ns(responses=wire), "gpt-fake", [{"role": "user", "content": "think"}],
        None, 1.0, 1, stream=False,
    )
    assert wire.calls == 1
    assert parsed.finish_reason == "max_tokens"
    assert parsed.content is None
    assert parsed.provider_items == [item]
    assert parsed.usage.total_tokens == 150
    assert parsed.usage.reasoning_tokens == 9
    session = build_session(env=local_environment_factory(), agent=FakeAgent(), llm=FakeLLMClient([parsed]))
    await session.run_loop()
    assert session.phase is SessionPhase.STOPPED
    assert session.used_tokens == 150

def test_completed_partial_tool_remains_a_protocol_error():
    from opencollab.adapters.llm.responses_provider import ResponsesProtocolError, parse_responses_response

    item = {**function_item("partial", "file_write", '{"path":'), "status": "incomplete"}
    with pytest.raises(ResponsesProtocolError):
        parse_responses_response(
            completed_response(output=[item]), [{"role": "user", "content": "write"}], expected_model="gpt-fake",
        )

def test_completed_hidden_reasoning_remains_empty_output():
    from opencollab.adapters.llm.responses_provider import ResponsesEmptyOutputError, parse_responses_response

    with pytest.raises(ResponsesEmptyOutputError):
        parse_responses_response(
            completed_response(output=[{"type": "reasoning", "id": "rs_1", "summary": []}]),
            [{"role": "user", "content": "think"}], expected_model="gpt-fake",
        )

@pytest.mark.parametrize(("model", "streamed"), [("gpt-5.3-codex", True), ("o1-pro", False)])
@pytest.mark.parametrize(("final_text", "final_phase", "budget_stop", "tool_stop"), [
    pytest.param(None, None, False, None, id="commentary-only"),
    pytest.param("The verified count was 42. The next yard", "final_answer", False, None, id="phased-answer"),
    pytest.param("The verified count was 42. The next yard", None, False, None, id="unphased-answer"),
    pytest.param("The verified count was 42.", "final_answer", True, None, id="budget-phased"),
    pytest.param("The verified count was 42.", None, True, None, id="budget-unphased"),
    pytest.param(None, None, False, "truncated", id="tool-truncated"),
    pytest.param(None, None, True, "budget", id="tool-budget"),
    pytest.param(None, None, False, "cancel", id="tool-cancel"),
    pytest.param("The report is ready.", "final_answer", False, "truncated", id="tool-truncated-with-answer"),
    pytest.param("The report is ready.", "final_answer", True, "budget", id="tool-budget-with-answer"),
    pytest.param("The report is ready.", "final_answer", False, "cancel", id="tool-cancel-with-answer"),
])
async def test_resuming_a_stopped_response_preserves_emitted_text(
    tmp_path, monkeypatch, local_environment_factory, model, streamed, final_text, final_phase, budget_stop, tool_stop,
):
    usage_log = tmp_path / "usage.jsonl"
    monkeypatch.setenv("OPENCOLLAB_API_USAGE_LOG", str(usage_log))
    monkeypatch.setenv("OPENCOLLAB_BUDGET_NUDGE_MODE", "off")
    monkeypatch.setenv("OPENCOLLAB_WRITE_NUDGE_MODE", "off")
    commentary = "I counted 42 crates in the west yard."
    answer = "I verified the west-yard count."
    first_request = "Measure shipments."
    followup = "What did you verify?"
    requests = []
    cancel, entered, release = asyncio.Event(), asyncio.Event(), asyncio.Event()
    over_budget_input = 4000 if tool_stop else 400

    async def handler(request):
        body = json.loads(request.content)
        requests.append(body)
        initial = len(requests) == 1
        if initial and tool_stop == "cancel":
            entered.set()
            await release.wait()
        truncated = initial and not budget_stop and tool_stop != "cancel"
        if initial:
            items = []
            if truncated or tool_stop:
                items.append({**message_item(commentary), "id": "msg_progress", "phase": "commentary"})
            if tool_stop:
                items.append(function_item("read_receipt", "file_read", '{"path":"receipt.txt"}'))
            if final_text is not None:
                final_item = message_item(final_text)
                if truncated:
                    final_item["status"] = "incomplete"
                if final_phase is not None:
                    final_item["phase"] = final_phase
                items.append(final_item)
        else:
            items = [{**message_item(answer), "phase": "final_answer"}]
        status = "incomplete" if truncated else "completed"
        input_tokens = over_budget_input if initial and budget_stop else 120
        output_tokens = 30 if initial else 6
        response = {
            "id": f"resp_{len(requests)}", "object": "response", "status": status, "model": model,
            "output": items, "error": None,
            "incomplete_details": {"reason": "max_output_tokens"} if truncated else None,
            "usage": {"input_tokens": input_tokens, "output_tokens": output_tokens,
                      "total_tokens": input_tokens + output_tokens},
        }
        if not body["stream"]:
            return http_response(request, 200, json=response)
        events = [
            {"type": "response.output_item.done", "output_index": index, "item": item}
            for index, item in enumerate(items)
        ]
        events.append({"type": f"response.{status}", "response": response})
        payload = "".join(f"data: {json.dumps(event)}\n\n" for event in events)
        return http_response(request, 200, headers={"content-type": "text/event-stream"}, text=payload)

    install_sdk_transport(monkeypatch, "openai", handler)
    env = local_environment_factory(str(tmp_path))
    agent = Agent(
        name="inventory", system_prompt="Check shipments.", provider="openai", model=model,
        wire_protocol="responses", api_key=tmp_path.name, base_url="https://fixture.invalid/v1",
        max_tokens_per_step=30, tools=[FileReadTool()] if tool_stop else [],
    )
    checkpoint = tmp_path / "truncated.json"
    partial = final_text or commentary
    assistant = {"role": "assistant", "content": partial}
    partial_phase = "commentary" if final_text is None else final_phase
    if partial_phase is not None:
        assistant["phase"] = partial_phase
    assistant_history = [assistant]
    if final_text is not None and (not budget_stop or tool_stop):
        assistant_history.insert(0, {"role": "assistant", "content": commentary, "phase": "commentary"})
    initial_usage = over_budget_input + 30 if budget_stop else 150
    budget = over_budget_input * 3 // 4 if budget_stop else 1_000_000
    session = build_session(agent=agent, env=env, max_budget_tokens=budget)
    try:
        await session.add_user_message(first_request)
        if tool_stop == "cancel":
            running = asyncio.create_task(session.run_loop(cancel))
            try:
                await asyncio.wait_for(entered.wait(), 5)
                cancel.set()
                release.set()
                assert await asyncio.wait_for(running, 5) == partial
            finally:
                if not running.done():
                    running.cancel()
                    await asyncio.gather(running, return_exceptions=True)
        else:
            assert await session.run_loop() == partial
        assert session.phase is SessionPhase.STOPPED
        assert session.used_tokens == initial_usage
        session.save(str(checkpoint))
    finally:
        await session.aclose()

    saved = OpenCollab.read_session_snapshot(checkpoint)
    state = saved["session_state"]
    reason = "output truncated: provider reached its generation limit"
    if budget_stop:
        reason = f"budget exceeded after model call: {initial_usage} tokens used"
    if tool_stop == "cancel":
        reason = "interrupted by user"
    assert state["terminal_reason"] == reason
    assert state["used_tokens"] == initial_usage
    assert [
        {key: value for key, value in message.items() if key != "timestamp"}
        for message in saved["messages"] if message["role"] == "assistant"
    ] == assistant_history
    resumed = load_session(str(checkpoint), agent, env=env)
    try:
        await resumed.add_user_message(followup)
        assert await resumed.run_loop() == answer
        assert resumed.phase is SessionPhase.DONE
        assert resumed.used_tokens == initial_usage + 126
    finally:
        await resumed.aclose()

    first, later = requests
    assert first["stream"] is later["stream"] is streamed
    assert first["max_output_tokens"] == later["max_output_tokens"] == 30
    assert later["input"] == [
        {"role": "user", "content": first_request},
        *assistant_history,
        {"role": "user", "content": followup},
    ]
    assert [json.loads(line)["usage"]["total_tokens"] for line in usage_log.read_text().splitlines()] == [
        initial_usage, 126,
    ]
