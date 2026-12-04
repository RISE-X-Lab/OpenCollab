from __future__ import annotations

import asyncio
import json

import pytest

from opencollab import OpenCollab
from opencollab.adapters.tools.fs import FileReadTool
from opencollab.application.event_bus import EventBus
from opencollab.bootstrap import build_session, load_session
from opencollab.domain.agent import Agent
from opencollab.environments import local_environment
from tests.support.provider_sdk_http import completion_http_response, http_response, install_sdk_transport
from tests.support.responses_provider_test_support import function_item, message_item


async def test_native_tool_batch_delivers_commentary_before_stalled_handoff(tmp_path, monkeypatch):
    path = tmp_path / "export.json"
    continuation = tmp_path / "working.json"
    usage_log = tmp_path / "usage.jsonl"
    (tmp_path / "north.txt").write_text("North yard has 17 crates.\n", encoding="utf-8")
    (tmp_path / "south.txt").write_text("South yard has 42 crates.\n", encoding="utf-8")
    monkeypatch.setenv("OPENCOLLAB_API_USAGE_LOG", str(usage_log))
    monkeypatch.setenv("OPENCOLLAB_BUDGET_NUDGE_MODE", "off")
    monkeypatch.setenv("OPENCOLLAB_WRITE_NUDGE_MODE", "off")
    progress = "I will check both yards."
    response_text = "The north yard has 17 crates."
    items = [
        {**message_item(progress), "id": "msg_progress", "phase": "commentary"},
        function_item("north", "file_read", '{"path":"north.txt"}'),
        function_item("south", "file_read", '{"path":"south.txt"}'),
    ]
    requests, observed, reads = [], [], []
    saved = asyncio.Event()

    def peer(request):
        body = json.loads(request.content)
        requests.append(body["input"])
        if len(requests) > 1:
            return completion_http_response(request, text=response_text, output_tokens=7)
        response = {
            "id": "resp_inventory", "object": "response", "status": "completed", "model": body["model"],
            "output": items, "error": None, "incomplete_details": None,
            "usage": {"input_tokens": 2, "output_tokens": 5, "total_tokens": 7},
        }
        events = [
            *({"type": "response.output_item.done", "output_index": index, "item": item}
              for index, item in enumerate(items)),
            {"type": "response.completed", "response": response},
        ]
        stream = "".join(f"event: {event['type']}\ndata: {json.dumps(event)}\n\n" for event in events)
        return http_response(request, 200, headers={"content-type": "text/event-stream"}, text=stream)

    async def observe(event):
        if event.type == "text_delta":
            observed.append(event.data["content"])
        elif event.type == "tool_end" and event.data["tool_call_id"] == "north":
            source.save(str(path))
            saved.set()
            await asyncio.Future()

    class RecordingRead(FileReadTool):
        async def execute_with_runtime(self, params, runtime):
            reads.append(params["path"])
            return await super().execute_with_runtime(params, runtime)

    install_sdk_transport(monkeypatch, "openai", peer)
    environment = local_environment(tmp_path)
    agent = Agent(
        name="inventory", system_prompt="Report the inventory.", model="gpt-4o", provider="openai",
        api_key=tmp_path.name, base_url="https://fixture.invalid/v1", tools=[RecordingRead()],
        wire_protocol="responses", llm_max_retries=0,
    )
    options = {"agent": agent, "env": environment, "max_budget_tokens": 30_000}
    source = build_session(**options, event_sink=EventBus(observe))
    running = restored = None
    try:
        await source.add_user_message("Check both yards.")
        running = asyncio.create_task(source.run_loop())
        await asyncio.wait_for(saved.wait(), 5)
        running.cancel()
        with pytest.raises(asyncio.CancelledError):
            await running
        await source.aclose()
        exported = OpenCollab.read_session_snapshot(path)
        assert exported["session_state"]["phase"] == "executing_tools"
        assert exported["session_state"]["used_tokens"] == 7

        restored = load_session(str(path), **options, auto_save_path=str(continuation))
        assert await asyncio.wait_for(restored.run_loop(), 5) == response_text
        assert reads == ["north.txt"]
        assert len(requests) == 2
        assert requests[1][1:4] == items
        outputs = requests[1][4:]
        assert [item["call_id"] for item in outputs] == ["north", "south"]
        assert "North yard has 17 crates." in outputs[0]["output"]
        assert "interrupted by session restore" in outputs[1]["output"]
        assert OpenCollab.read_session_snapshot(continuation)["session_state"]["used_tokens"] == 16
        assert [json.loads(line)["usage"]["total_tokens"] for line in usage_log.read_text().splitlines()] == [7, 9]
        assert observed == [progress]
    finally:
        if running is not None and not running.done():
            running.cancel()
            await asyncio.gather(running, return_exceptions=True)
        await source.aclose()
        if restored is not None:
            await restored.aclose()
        await environment.cleanup()
