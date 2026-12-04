from __future__ import annotations

import asyncio
import json

import pytest

from opencollab import OpenCollab, RunControl
from opencollab.adapters.env import LocalEnvironment
from opencollab.adapters.llm.client import LLMClient
from opencollab.application.compaction_prompt import transcript_recovery_note
from opencollab.bootstrap import build_session, load_session
from opencollab.domain.agent import Agent
from tests.support.provider_sdk_http import http_response, install_sdk_transport


@pytest.mark.parametrize("provider, model", [("openai", "gpt-4o"), ("anthropic", "claude-opus-5-5")])
@pytest.mark.parametrize("entry", ["uninterrupted", "same-path", "relocated", "historical"])
async def test_paid_summary_survives_restart_and_a_new_user_turn(monkeypatch, tmp_path, provider, model, entry):
    usage_path = tmp_path / "usage.jsonl"
    monkeypatch.setenv("OPENCOLLAB_API_USAGE_LOG", str(usage_path))
    monkeypatch.setenv("OPENCOLLAB_BUDGET_NUDGE_MODE", "off")
    monkeypatch.setenv("OPENCOLLAB_WRITE_NUDGE_MODE", "off")
    answer_started = asyncio.Event()
    release_answer = asyncio.Event()
    requests = []
    answer_requests = []
    source = tmp_path / "source.json"
    target = tmp_path / "reopened.json" if entry == "relocated" else source
    first_question = "Which archive has the shipping records?"
    next_question = "Which reading room is open?"
    note = (
        "The shipping records are in the west annex. Reading room 3 is open. "
        f"The sample's original label is {source}."
    )
    system = "Help with the archive inventory."
    anthropic = provider == "anthropic"

    async def peer(request):
        body = json.loads(request.content)
        latest = json.dumps(body["messages"][-1]["content"])
        summary = "Your task is to create a detailed summary" in latest
        requests.append((summary, latest))
        if summary:
            text, input_tokens, output_tokens = f"<summary>{note}</summary>", 12_000, 18
        else:
            answer_requests.append(json.dumps(body["messages"]))
            assert "Summary:" in answer_requests[-1] and note in answer_requests[-1]
            if not answer_started.is_set():
                answer_started.set()
                await release_answer.wait()
            assert first_question in latest or next_question in latest
            text = "Reading room 3." if next_question in latest else "West annex."
            input_tokens, output_tokens = 200, 4
        if anthropic:
            payload = {
                "id": "msg_archive", "type": "message", "role": "assistant", "model": body["model"],
                "content": [{"type": "text", "text": text}], "stop_reason": "end_turn", "stop_sequence": None,
                "usage": {"input_tokens": input_tokens, "output_tokens": output_tokens},
            }
        else:
            payload = {
                "id": "chat_archive", "object": "chat.completion", "model": body["model"], "created": 1,
                "choices": [{"index": 0, "message": {"role": "assistant", "content": text}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": input_tokens, "completion_tokens": output_tokens,
                          "total_tokens": input_tokens + output_tokens},
            }
        return http_response(request, 200, json=payload)

    install_sdk_transport(monkeypatch, provider, peer)
    env = LocalEnvironment(str(tmp_path))
    agent = Agent(
        name="archive", provider=provider, model=model, system_prompt=system, max_tokens_per_step=512,
        thinking=anthropic, thinking_params={"thinking": {"type": "adaptive"}} if anthropic else {},
    )
    try:
        async with LLMClient(
            model=model, provider=provider,
            api_key="controlled-test",  # pragma: allowlist secret
            base_url="https://controlled.invalid/v1", max_retries=0, context_window=40_000,
        ) as client:
            options = dict(agent=agent, llm=client, env=env, max_budget_tokens=18_000,
                           run_control=RunControl(history_trigger_tokens=7_000))
            session = build_session(**options, auto_save_path=str(source))
            session.messages = [
                {"role": "system", "content": system},
                {"role": "user", "content": note + " inventory archive catalog" * 700},
                {"role": "assistant", "content": "I recorded the location."},
                {"role": "user", "content": "Supporting catalogue notes." + " box folder archive" * 450},
                {"role": "assistant", "content": "I recorded the box and folder numbers."},
                {"role": "user", "content": "Recent index updates." + " department revision catalog" * 400},
                {"role": "assistant", "content": "I recorded the index updates."},
            ]
            session.save(str(source))
            assert "history_summary" not in OpenCollab.read_session_snapshot(source)["session_state"]
            if entry == "historical":
                await session.aclose()
                session = load_session(str(source), **options, auto_save_path=str(source))
            await session.add_user_message(first_question)
            running = asyncio.create_task(session.run_loop())
            try:
                await asyncio.wait_for(answer_started.wait(), 5)
                saved = OpenCollab.read_session_snapshot(source)
                assert saved["session_state"]["used_tokens"] == 12_018
                refs = saved["session_state"]["history_summary"]["segment"]
                assert refs and refs == list(range(1, len(refs) + 1))
                assert saved["session_state"]["history_summary"]["summary"] == f"Summary:\n{note}"
                assert saved["messages"][1]["content"].startswith(note)
                assert all(not message.get("compacted") for message in saved["messages"])
                if entry in {"same-path", "relocated"}:
                    source_files = [source, source.with_suffix(".json.journal")]
                    captured = {path: path.read_bytes() for path in source_files if path.exists()}
                    running.cancel()
                    with pytest.raises(asyncio.CancelledError):
                        await running
                    await session.aclose()
                    for original, reopened in zip(source_files, [target, target.with_suffix(".json.journal")]):
                        if entry == "relocated":
                            original.unlink(missing_ok=True)
                        if original in captured:
                            reopened.write_bytes(captured[original])
                        else:
                            reopened.unlink(missing_ok=True)
                    if entry == "relocated":
                        assert all(not path.exists() for path in source_files)
                    session = load_session(str(target), **options, auto_save_path=str(target))
                    assert session.used_tokens == 12_018
                    assert await session.run_loop() == "West annex."
                else:
                    release_answer.set()
                    assert await running == "West annex."
                assert session.used_tokens == 12_222
                assert session.step_count == 1
                await session.add_user_message(next_question)
                assert await session.run_loop() == "Reading room 3."
                assert session.used_tokens == 12_426
                assert session.step_count == 2
            finally:
                release_answer.set()
                await asyncio.gather(running, return_exceptions=True)
                await session.aclose()
    finally:
        await env.cleanup()

    assert sum(summary for summary, _ in requests) == 1
    assert next_question in requests[-1][1] and first_question not in requests[-1][1]
    assert len(requests) == (4 if entry in {"same-path", "relocated"} else 3)
    archive_notes = [
        [str(path) for path in dict.fromkeys((source, target)) if transcript_recovery_note(str(path)) in request]
        for request in answer_requests
    ]
    assert archive_notes == [[str(source)], *([[str(target)]] * (len(answer_requests) - 1))]
    usage = [json.loads(line)["usage"]["total_tokens"] for line in usage_path.read_text().splitlines()]
    assert [tokens for tokens in usage if tokens] == [12_018, 204, 204]
