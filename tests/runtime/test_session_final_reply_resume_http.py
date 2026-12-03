from __future__ import annotations

import asyncio
import json

import pytest

from opencollab import OpenCollab
from opencollab.adapters.trace import Tracer
from opencollab.application.event_bus import EventBus
from opencollab.bootstrap import build_session, load_session
from opencollab.domain.agent import Agent
from opencollab.environments import local_environment
from opencollab.tools import builtin_tools
from tests.support.asyncio_test_support import assert_cancel_reason
from tests.support.provider_sdk_http import completion_http_response, http_response, install_sdk_transport


@pytest.mark.parametrize("finish_reason", ["stop", "tool_calls", "length", "content_filter"])
async def test_cancelled_observer_preserves_the_provider_reply_disposition(tmp_path, monkeypatch, finish_reason):
    path, export, usage_log = (tmp_path / name for name in ("session.json", "export.json", "usage.jsonl"))
    first, second, followup = "What is the title?", "Count the entries.", "Repeat the title."
    first_answer, displayed = "Orchard.", "There are 42 entries."
    recovered_answer, followup_answer = "The final count is 42.", "The title is Orchard."
    requests = []
    entered = asyncio.Event()
    reads_saved_reply = finish_reason in {"stop", "content_filter"}
    status = "done" if finish_reason == "stop" else "stopped"

    def provider(request):
        messages = json.loads(request.content)["messages"]
        requests.append(messages)
        last = messages[-1].get("content")
        if last == second:
            payload = completion_http_response(request, text=displayed).json()
            choice, = payload["choices"]
            choice["finish_reason"] = finish_reason
            if finish_reason == "tool_calls":
                choice["message"]["tool_calls"] = [{
                    "id": "record", "type": "function", "function": {"name": "file_write", "arguments": json.dumps({
                        "path": "count.txt", "mode": "create", "content": "42\n",
                    })},
                }]
            return http_response(request, 200, json=payload)
        answer = {first: first_answer, followup: followup_answer}.get(last, recovered_answer)
        return completion_http_response(request, text=answer)

    async def observe(event):
        if event.type == "text_delta" and event.data["content"] == displayed:
            source.save(str(export))
            entered.set()
            await asyncio.Future()

    monkeypatch.setenv("OPENCOLLAB_API_USAGE_LOG", str(usage_log))
    monkeypatch.setenv("OPENCOLLAB_BUDGET_NUDGE_MODE", "off")
    monkeypatch.setenv("OPENCOLLAB_WRITE_NUDGE_MODE", "off")
    install_sdk_transport(monkeypatch, "openai", provider)
    env = local_environment(tmp_path)
    agent = Agent(
        name="inventory", system_prompt="Report the inventory.", model="gpt-4o", provider="openai",
        api_key=tmp_path.name, base_url="https://fixture.invalid/v1", tools=builtin_tools("file_write"),
        wire_protocol="chat_completions",
    )
    options = {"agent": agent, "env": env, "auto_save_path": str(path), "max_budget_tokens": 30_000}
    tracer = Tracer("source", output_dir=str(tmp_path), filename="trajectory.jsonl")
    source = build_session(**options, event_sink=EventBus(observe), tracer=tracer)
    running = restored = resumed_tracer = None
    try:
        await source.add_user_message(first)
        assert await source.run_loop() == first_answer
        await source.add_user_message(second)
        running = asyncio.create_task(source.run_loop())
        await asyncio.wait_for(entered.wait(), 5)
        running.cancel("observer interrupted")
        with pytest.raises(asyncio.CancelledError) as cancelled:
            await running
        assert_cancel_reason(cancelled.value, "observer interrupted")
        await source.aclose()
        tracer.close()

        before_cancel = OpenCollab.read_session_snapshot(export)
        after_cancel = OpenCollab.read_session_snapshot(path)
        assert after_cancel["session_state"]["phase"] == status
        assert after_cancel["session_state"]["used_tokens"] == 8
        assert sum(row.get("content") == displayed for row in after_cancel["messages"]) == 1
        observed_phase = {"stop": "done", "tool_calls": "handling_response"}.get(finish_reason, "stopped")
        assert before_cancel["session_state"]["phase"] == observed_phase
        if finish_reason == "stop":
            working = tmp_path / "working.json"
            visible = load_session(str(export), **{**options, "auto_save_path": str(working)})
            try:
                assert await visible.run_loop() == displayed
                assert await visible.run_loop() == displayed
                assert OpenCollab.read_session_snapshot(working)["session_state"]["used_tokens"] == 8
                assert len(requests) == 2
            finally:
                await visible.aclose()
        trace_path = tmp_path / "trajectory.jsonl"
        source_trace = trace_path.read_bytes()
        rows = [json.loads(line) for line in source_trace.splitlines()]
        assert sum(row["type"] == "llm_call" for row in rows) == 2
        if reads_saved_reply:
            assert [row["payload"]["phase"] for row in rows if row["type"] == "session_terminal"] == ["done", status]

        resumed_tracer = Tracer("resumed", output_dir=str(tmp_path), filename=trace_path.name)
        restored = load_session(str(path), **options, tracer=resumed_tracer)
        resumed_tracer.flush()
        trace_after_load = trace_path.read_bytes()
        expected = displayed if reads_saved_reply else recovered_answer
        assert await restored.run_loop() == expected
        assert await restored.run_loop() == expected
        assert len(requests) == (2 if reads_saved_reply else 3)
        if reads_saved_reply:
            resumed_tracer.flush()
            assert trace_path.read_bytes() == trace_after_load
            assert OpenCollab.read_session_snapshot(path)["session_state"]["used_tokens"] == 8
        elif finish_reason == "tool_calls":
            tool_result = requests[-1][-1]
            assert tool_result["tool_call_id"] == "record"
            assert "interrupted by session cancellation" in tool_result["content"]
        assert not (tmp_path / "count.txt").exists()

        await restored.add_user_message(followup)
        assert await restored.run_loop() == followup_answer
        final = OpenCollab.read_session_snapshot(path)
        assert requests[-1][-1] == {"role": "user", "content": followup}
        assert final["messages"][-1]["content"] == followup_answer
        ledger = [json.loads(line)["usage"]["total_tokens"] for line in usage_log.read_text().splitlines()]
        assert ledger == [4] * (3 if reads_saved_reply else 4)
        assert final["session_state"]["used_tokens"] == sum(ledger)
    finally:
        if running is not None and not running.done():
            running.cancel()
            await asyncio.gather(running, return_exceptions=True)
        if restored is not None:
            await restored.aclose()
        if resumed_tracer is not None:
            resumed_tracer.close()
        await source.aclose()
        tracer.close()
        await env.cleanup()
