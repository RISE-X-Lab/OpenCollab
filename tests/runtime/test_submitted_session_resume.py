"""Restore the assistant answer accepted before a submission event was interrupted."""

from __future__ import annotations

import asyncio
import json
import os

import pytest

from opencollab import OpenCollab
from opencollab.adapters.tools.submit import SubmitTool
from opencollab.application.event_bus import EventBus
from opencollab.bootstrap import build_session, load_session
from opencollab.domain.agent import Agent
from opencollab.environments import local_environment
from tests.support.provider_sdk_http import completion_http_response, http_response, install_sdk_transport


@pytest.mark.parametrize("scene", [
    "cancel", "deadline", "completed", "before_submit", "live_cancel", "live_step_end", "live_before_submit",
])
async def test_reopen_accepted_submission_once(tmp_path, monkeypatch, scene):
    monkeypatch.chdir(tmp_path)
    for key in tuple(os.environ):
        if key.startswith(("OPENCOLLAB_", "OPENAI_", "ANTHROPIC_", "DASHSCOPE_")):
            monkeypatch.delenv(key)
    usage_path = tmp_path / "usage.jsonl"
    monkeypatch.setenv("OPENCOLLAB_API_USAGE_LOG", str(usage_path))
    monkeypatch.setenv("OPENCOLLAB_BUDGET_NUDGE_MODE", "off")
    monkeypatch.setenv("OPENCOLLAB_WRITE_NUDGE_MODE", "off")
    summary = "The intake audit verified 42 complete records."
    answer = {"role": "assistant", "content": summary}
    requests = []
    entered, release = asyncio.Event(), asyncio.Event()
    live = scene.startswith("live_")
    before_submit = scene in {"before_submit", "live_before_submit"}
    if before_submit:
        held_event = "tool_start"
    elif scene == "live_step_end":
        held_event = "step_end"
    else:
        held_event = "tool_end"

    async def observe(event):
        if scene != "completed" and event.type == held_event and (
            held_event == "step_end" or event.data.get("tool") == "submit"
        ):
            entered.set()
            await release.wait()

    def respond(request):
        body = json.loads(request.content)
        requests.append(body["messages"])
        if len(requests) > 1:
            return completion_http_response(request, output_tokens=13, text="Follow-up complete.")
        return http_response(request, 200, json={
            "id": "submit-intake", "object": "chat.completion", "created": 1, "model": body["model"],
            "choices": [{"index": 0, "finish_reason": "tool_calls", "message": {
                "role": "assistant", "content": None,
                "tool_calls": [{"id": "submission", "type": "function", "function": {
                    "name": "submit", "arguments": json.dumps({"summary": summary}),
                }}],
            }}],
            "usage": {"prompt_tokens": 2, "completion_tokens": 3, "total_tokens": 5},
        })

    install_sdk_transport(monkeypatch, "openai", respond)
    provider = {
        "provider": "openai", "model": "fixture-model",
        "api_key": tmp_path.name, "base_url": "https://fixture.invalid/v1",
    }
    transport = {"wire_protocol": "chat_completions", "llm_max_retries": 0}

    def agent():
        return Agent(name="auditor", system_prompt="Report the intake audit.", tools=[SubmitTool()],
                     **provider, **transport)

    path = tmp_path / "session.json"
    recovered_path = tmp_path / "recovered.json"
    environment = local_environment(tmp_path)
    turn = original = restored = None
    try:
        if scene == "deadline":
            emit = EventBus.emit

            async def emit_with_observer(bus, event):
                await observe(event)
                await emit(bus, event)

            monkeypatch.setattr(EventBus, "emit", emit_with_observer)
            config = tmp_path / "team.yaml"
            config.write_text(
                "entry: auditor\nroles:\n  auditor:\n"
                "    prompt: Report the intake audit.\n    tools: [submit]\n",
                encoding="utf-8",
            )
            app = OpenCollab(tmp_path, config=transport, **provider)
            artifacts = tmp_path / "artifacts"
            turn = asyncio.create_task(app.team(
                "Audit intake records.", config=config, artifacts=artifacts,
                trace=False, use_worktrees=False, budget=50_000, timeout=2, cleanup_timeout=2,
            ))
            await asyncio.wait_for(entered.wait(), 2)
            result = await asyncio.wait_for(turn, 4)
            assert (result.status, result.reason, result.output, result.tokens) == (
                "stopped", "timeout", summary, 5,
            )
            path, = artifacts.glob("agent_0_*.json")
        else:
            original = build_session(
                agent=agent(), env=environment, event_sink=EventBus(observe),
                auto_save_path=str(path), max_budget_tokens=50_000,
            )
            await original.add_user_message("Audit intake records.")
            turn = asyncio.create_task(original.run_loop())
            if scene == "completed":
                assert await asyncio.wait_for(turn, 3) == summary
            else:
                await asyncio.wait_for(entered.wait(), 10)
                assert original.state.submitted_summary == (None if before_submit else summary)
                assert original.messages.count(answer) == int(scene == "live_step_end")
                turn.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await asyncio.wait_for(turn, 3)
            if not live:
                await original.aclose()

        saved = OpenCollab.read_session_snapshot(path)
        saved_state = saved["session_state"]
        expected_count = int(not before_submit)
        assert saved_state["used_tokens"] == 5
        assert saved_state["phase"] == ("done" if scene == "completed" else "stopped")
        if live:
            release.set()
            active = original
        else:
            for source in (path, path, recovered_path):
                restored = load_session(
                    str(source), agent=agent(), env=environment,
                    auto_save_path=str(recovered_path), max_budget_tokens=50_000,
                )
                assert restored.used_tokens == 5
                assert restored.phase.value == saved_state["phase"]
                assert restored.state.terminal_reason == saved_state["terminal_reason"]
                assert restored.messages.count(answer) == expected_count
                await restored.aclose()

            restored = load_session(
                str(recovered_path), agent=agent(), env=environment,
                auto_save_path=str(recovered_path), max_budget_tokens=50_000,
            )
            active = restored

        await active.add_user_message("Recall the intake audit.")
        assert await active.run_loop() == "Follow-up complete."
        assert active.used_tokens == 20
        assert len(requests) == 2
        assert requests[-1].count(answer) == expected_count
        results = [row for row in requests[-1] if row["role"] == "tool"]
        assert [row["tool_call_id"] for row in results] == ["submission"]
        if expected_count:
            assert results[0]["content"] == "Submitted. Your turn ends here."
            assert requests[-1][-3:-1] == [results[0], answer]
        else:
            assert "interrupted by session cancellation" in results[0]["content"]
        final = OpenCollab.read_session_snapshot(active.auto_save_path)
        assert final["session_state"]["used_tokens"] == 20
        assert sum(row["role"] == "assistant" and row.get("content") == summary and not row.get("tool_calls")
                   for row in final["messages"]) == expected_count
        ledger = [json.loads(line)["usage"]["total_tokens"] for line in usage_path.read_text().splitlines()]
        assert ledger == [5, 15]
    finally:
        release.set()
        if turn is not None and not turn.done():
            turn.cancel()
            await asyncio.gather(turn, return_exceptions=True)
        if original is not None:
            await original.aclose()
        if restored is not None:
            await restored.aclose()
        await environment.cleanup()
