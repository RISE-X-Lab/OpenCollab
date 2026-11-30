from __future__ import annotations

import asyncio
import errno
import json
import threading
from pathlib import Path

import pytest

from opencollab import OpenCollab, RunControl, RunError
from opencollab.adapters import _env_local
from tests.support.provider_sdk_http import completion_http_response, http_response, install_sdk_transport
from tests.support.session_characterization_test_support import FakeTool


@pytest.mark.parametrize("outcome", ["retry", "permanent"])
async def test_run_control_waits_for_owned_environment_cleanup(tmp_path, monkeypatch, outcome):
    artifacts = tmp_path / "artifacts"
    retry_entered, release_retry = threading.Event(), threading.Event()
    environments, paths, events, requests, failures = [], [], [], [], []
    unlink_calls = 0
    answer = "The verified quantity is 42."

    class StageEvidence(FakeTool):
        async def execute_with_runtime(self, args, runtime):
            environments.append(runtime.environment)
            paths.append(Path(await runtime.environment.write_temp_file(
                "quantity=42\n", prefix="agent-evidence-",
            )))
            return "Temporary evidence staged."

    def respond(request):
        received = json.loads(request.content)
        requests.append(received["model"])
        if any(message["role"] == "tool" for message in received["messages"]):
            return completion_http_response(request, text=answer)
        payload = completion_http_response(request).json()
        payload["choices"][0]["finish_reason"] = "tool_calls"
        payload["choices"][0]["message"].update(content=None, tool_calls=[{
            "id": "create-evidence", "type": "function",
            "function": {"name": "stage_evidence", "arguments": "{}"},
        }])
        return http_response(request, 200, json=payload)

    unlink = _env_local.unlink_regular_file_durable_at

    def faulty_unlink(fd, workspace, path):
        nonlocal unlink_calls
        if not str(path).startswith("agent-evidence-"):
            return unlink(fd, workspace, path)
        unlink_calls += 1
        if unlink_calls == 1 or outcome == "permanent":
            error = OSError(errno.EIO, "cannot remove staged evidence")
            failures.append(error)
            raise error
        retry_entered.set()
        assert release_retry.wait(12)
        return unlink(fd, workspace, path)

    install_sdk_transport(monkeypatch, "openai", respond)
    monkeypatch.setattr(_env_local, "unlink_regular_file_durable_at", faulty_unlink)
    monkeypatch.setenv("OPENCOLLAB_API_USAGE_LOG", str(tmp_path / "usage.jsonl"))
    monkeypatch.setenv("OPENCOLLAB_BUDGET_NUDGE_MODE", "off")
    monkeypatch.setenv("OPENCOLLAB_WRITE_NUDGE_MODE", "off")
    app = OpenCollab(
        tmp_path, provider="openai", model="gpt-4o", api_key=tmp_path.name,
        base_url="https://fixture.invalid/v1",
        config={"llm_max_retries": 0, "wire_protocol": "chat_completions", "llm_stream_chat": False},
    )

    def observe(event):
        if event.type == "cleanup_completed":
            events.append((paths[0].is_file(), unlink_calls, event.used_tokens))

    task = asyncio.create_task(app.agent2(
        "Verify the inventory.", tools=[StageEvidence("stage_evidence")], artifacts=artifacts,
        trace=False, cleanup_timeout=4, budget=20_000, run_control=RunControl(on_event=observe),
    ))
    try:
        if outcome == "retry":
            assert await asyncio.to_thread(retry_entered.wait, 8)
            assert paths[0].read_text() == "quantity=42\n"
            assert events == []
            release_retry.set()
            result = await asyncio.wait_for(asyncio.shield(task), 10)
            assert (result.status, result.output, result.tokens) == ("completed", answer, 8)
            assert result.metrics["execution_quiesced"] is True
            assert events == [(False, 2, 8)]
        else:
            with pytest.raises(RunError, match="cleanup or persistence") as failure:
                await asyncio.wait_for(asyncio.shield(task), 10)
            error = failure.value
            while error is not None and error is not failures[-1]:
                error = error.__cause__
            assert error is failures[-1]
            assert paths[0].read_text() == "quantity=42\n"
            assert events == []
        snapshot = app.read_session_snapshot(artifacts / "agent.json")
        assert unlink_calls == 2 and requests == ["gpt-4o", "gpt-4o"]
        assert snapshot["messages"][-1]["content"] == answer
        assert snapshot["session_state"]["used_tokens"] == 8
    finally:
        release_retry.set()
        if not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        with monkeypatch.context() as scoped:
            scoped.setattr(_env_local, "unlink_regular_file_durable_at", unlink)
            for environment in environments:
                await environment.cleanup()
