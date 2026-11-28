"""Exercise per-turn final prompts on a reusable controlled session."""

from __future__ import annotations

import copy
import json

import pytest

from opencollab import BudgetDecision, RunControl
from opencollab.adapters.env import LocalEnvironment
from opencollab.adapters.llm.types import LLMResponse, Usage
from opencollab.application._anthropic_history import _RUN_FINAL_PROMPT_FIELD, _edited_anthropic_history
from opencollab.bootstrap import build_session, load_session
from opencollab.domain.agent import Agent
from tests.runtime.test_anthropic_preserved_history import _agent, _client
from tests.support.provider_sdk_http import completion_http_response, http_response, install_sdk_transport


@pytest.mark.parametrize("first_outcome", ["completed", "provider_error", "budget_refused"])
@pytest.mark.parametrize("shaping", [True, False], ids=["default-shaper", "no-shaper"])
async def test_new_user_turn_discards_previous_final_prompt(tmp_path, monkeypatch, first_outcome, shaping):
    monkeypatch.setenv("OPENCOLLAB_BUDGET_NUDGE_MODE", "off")
    monkeypatch.setenv("OPENCOLLAB_WRITE_NUDGE_MODE", "off")
    old_prompt = "Close the first branch and do not continue its review."
    if first_outcome == "budget_refused":
        old_prompt += " Review only the previous item." * 120
    finishing = True
    requests = []

    class Model:
        async def complete(self, messages, tools=None, **kwargs):
            assert all("_opencollab_run_final_prompt" not in row for row in messages)
            requests.append(copy.deepcopy(messages))
            if finishing and first_outcome == "provider_error":
                raise ConnectionError("local fixture provider unavailable")
            text = "First result." if finishing else "Second result."
            if not finishing and any(row.get("content") == old_prompt for row in messages):
                text = "The older instruction is still active."
            return LLMResponse(content=text, finish_reason="stop", usage=Usage(input_tokens=8, output_tokens=2))

    def decide(snapshot):
        return BudgetDecision(snapshot.soft_budget_tokens, final_prompt=old_prompt if finishing else None)

    environment = LocalEnvironment(str(tmp_path))
    session = build_session(
        env=environment, agent=Agent(name="inventory", system_prompt="Check the requested inventory."),
        llm=Model(), max_budget_tokens=500, run_control=RunControl(decide_budget=decide),
    )
    if not shaping:
        session.runner.shaper = None
    try:
        await session.add_user_message("Check the first inventory.")
        if first_outcome == "provider_error":
            with pytest.raises(ConnectionError, match="local fixture provider unavailable"):
                await session.run_loop()
        else:
            expected = "First result." if first_outcome == "completed" else ""
            assert await session.run_loop() == expected
        if first_outcome == "budget_refused":
            assert requests == [] and "budget exhausted before model call" in session.state.terminal_reason
        else:
            assert [row for row in requests[-1] if row.get("content") == old_prompt]
        assert all(row.get("content") != old_prompt for row in session.messages)

        finishing = False
        await session.add_user_message("Check the second inventory.")
        completed = await session.run_loop()
        expected_calls = 1 if first_outcome == "budget_refused" else 2
        assert len(requests) == expected_calls
        assert all(row.get("content") != old_prompt for row in requests[-1])
        assert completed == "Second result."
    finally:
        await session.aclose()
        await environment.cleanup()


@pytest.mark.parametrize("restored", [False, True], ids=["same-session", "restore"])
async def test_anthropic_final_prompt_applies_to_only_one_request(tmp_path, monkeypatch, restored):
    monkeypatch.setenv("OPENCOLLAB_BUDGET_NUDGE_MODE", "off")
    monkeypatch.setenv("OPENCOLLAB_WRITE_NUDGE_MODE", "off")
    monkeypatch.setenv("OPENCOLLAB_API_USAGE_LOG", str(tmp_path / "usage.jsonl"))
    old_prompt = "Close the first branch and do not continue its review."
    requests = []

    def respond(request):
        body = json.loads(request.content)
        requests.append(body)
        if len(requests) > 1:
            prompt_active = old_prompt in json.dumps(body["system"])
            text = "Older instruction still active." if prompt_active else "Second result."
            return completion_http_response(request, text=text)
        return http_response(request, 200, json={
            "id": "msg_first", "type": "message", "role": "assistant", "model": body["model"],
            "content": [
                {"type": "thinking", "thinking": "Read the first inventory.", "signature": "first-test-signature"},
                {"type": "text", "text": "First result."},
            ], "stop_reason": "end_turn", "stop_sequence": None,
            "usage": {"input_tokens": 60, "output_tokens": 10},
        })

    install_sdk_transport(monkeypatch, "anthropic", respond)
    environment = LocalEnvironment(str(tmp_path))
    control = RunControl(decide_budget=lambda snapshot: BudgetDecision(
        snapshot.soft_budget_tokens, final_prompt=old_prompt if not requests else None,
    ))
    async with _client() as model:
        options = dict(agent=_agent(), llm=model, env=environment, max_budget_tokens=10_000, run_control=control)
        session = build_session(**options)
        try:
            await session.add_user_message("Check the first inventory.")
            assert await session.run_loop() == "First result."
            assert old_prompt in json.dumps(requests[0]["system"])
            if restored:
                snapshot = tmp_path / "session.json"
                session.save(str(snapshot))
                await session.aclose()
                session = load_session(str(snapshot), **{**options, "run_control": None})

            await session.add_user_message("Check the second inventory.")
            output = await session.run_loop()
            assert len(requests) == 2 and old_prompt not in json.dumps(requests[1]["system"])
            assert "first-test-signature" not in json.dumps(requests[1]["messages"])
            assert "first-test-signature" in json.dumps(session.messages)
            assert output == "Second result."
        finally:
            await session.aclose()
            await environment.cleanup()


@pytest.mark.parametrize("renewed", [True, False], ids=["same-prompt", "changed-prompt"])
async def test_anthropic_tool_continuation_with_final_prompt(tmp_path, monkeypatch, renewed):
    monkeypatch.setenv("OPENCOLLAB_BUDGET_NUDGE_MODE", "off")
    monkeypatch.setenv("OPENCOLLAB_WRITE_NUDGE_MODE", "off")
    monkeypatch.setenv("OPENCOLLAB_API_USAGE_LOG", str(tmp_path / "usage.jsonl"))
    (tmp_path / "source.txt").write_text("There are 27 items.\n")
    first_prompt = "Finish by reporting the inventory total."
    second_prompt = first_prompt if renewed else "Report the regional breakdown as well."
    requests = []
    thinking = {"type": "thinking", "thinking": "", "signature": "tool-turn-signature"}
    tool_use = {"type": "tool_use", "id": "read-inventory", "name": "file_read", "input": {"path": "source.txt"}}

    def respond(request):
        body = json.loads(request.content)
        requests.append(body)
        if len(requests) == 1:
            return http_response(request, 200, json={
                "id": "msg_read", "type": "message", "role": "assistant", "model": body["model"],
                "content": [thinking, tool_use], "stop_reason": "tool_use", "stop_sequence": None,
                "usage": {"input_tokens": 60, "output_tokens": 10},
            })
        assistant, tool_result = body["messages"][-2:]
        assert assistant["content"] == ([thinking, tool_use] if renewed else [tool_use])
        result, = tool_result["content"]
        assert result["tool_use_id"] == "read-inventory"
        assert "There are 27 items." in result["content"]
        return completion_http_response(request, text="27 items.")

    def decide(snapshot):
        prompt = second_prompt if requests else first_prompt
        return BudgetDecision(
            snapshot.soft_budget_tokens, final_prompt=prompt if snapshot.reason == "request" else None,
        )

    install_sdk_transport(monkeypatch, "anthropic", respond)
    control = RunControl(decide_budget=decide)
    environment = LocalEnvironment(str(tmp_path))
    async with _client() as model:
        session = build_session(
            agent=_agent(), llm=model, env=environment, run_control=control, max_budget_tokens=10_000,
        )
        try:
            await session.add_user_message("Read the inventory.")
            assert await session.run_loop() == "27 items."
            assert session.used_tokens == 74
        finally:
            await session.aclose()
            await environment.cleanup()
    initial, followup = requests
    assert initial["system"].endswith(first_prompt)
    assert followup["system"].endswith(second_prompt)
    assert initial["tools"] == followup["tools"]


@pytest.mark.parametrize("reordered", [False, True], ids=["same-system", "developer-reordered"])
async def test_anthropic_final_prompt_renewal_checks_wire_system_order(tmp_path, monkeypatch, reordered):
    monkeypatch.setenv("OPENCOLLAB_API_USAGE_LOG", str(tmp_path / "usage.jsonl"))
    requests = []
    thinking = {"type": "thinking", "thinking": "", "signature": "system-order-signature"}
    tool_use = {"type": "tool_use", "id": "read-total", "name": "file_read", "input": {"path": "source.txt"}}

    def respond(request):
        body = json.loads(request.content)
        requests.append(body)
        if len(requests) == 1:
            return http_response(request, 200, json={
                "id": "msg_system_order", "type": "message", "role": "assistant", "model": body["model"],
                "content": [thinking, tool_use], "stop_reason": "tool_use", "stop_sequence": None,
                "usage": {"input_tokens": 60, "output_tokens": 10},
            })
        return completion_http_response(request, text="The total is 27.")

    system = {"role": "system", "content": "Report the total."}
    user = {"role": "user", "content": "Read the inventory."}
    developer = {"role": "developer", "content": "Include the units."}
    prompt = {"role": "system", "content": "Finish the inventory report.", _RUN_FINAL_PROMPT_FIELD: True}
    initial_messages = [system, user, prompt, developer] if reordered else [system, user, developer, prompt]
    options = {"tools": _agent().tool_schemas(), "thinking": True,
               "thinking_params": {"thinking": {"type": "adaptive"}}}
    install_sdk_transport(monkeypatch, "anthropic", respond)
    async with _client() as model:
        first = await model.complete(initial_messages, **options)
        assistant = {"role": "assistant", "content": first.content, "tool_calls": first.tool_calls,
                     "provider_state": first.provider_state}
        tool_result = {"role": "tool", "tool_call_id": "read-total", "content": "27 items."}
        continuation = _edited_anthropic_history(
            [*initial_messages, assistant, tool_result],
            [system, user, developer, assistant, tool_result, prompt],
        )
        assert (await model.complete(continuation, **options)).content == "The total is 27."

    initial, followup = requests
    assert followup["system"] == "\n\n".join(row["content"] for row in (system, developer, prompt))
    if reordered:
        assert initial["system"] == "\n\n".join(row["content"] for row in (system, prompt, developer))
    else:
        assert initial["system"] == followup["system"]
    assert followup["messages"][1]["content"] == ([tool_use] if reordered else [thinking, tool_use])
    assert followup["messages"][2]["content"] == [
        {"type": "tool_result", "tool_use_id": "read-total", "content": "27 items."},
    ]
