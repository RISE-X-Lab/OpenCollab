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
@pytest.mark.parametrize("ending", ["completed", "deadline", "caller"])
async def test_run_control_waits_for_owned_environment_cleanup(tmp_path, monkeypatch, outcome, ending):
    artifacts = tmp_path / "artifacts"
    retry_entered, release_retry = threading.Event(), threading.Event()
    answer_started, answer_stopped = asyncio.Event(), asyncio.Event()
    environments, paths, events, requests, failures = [], [], [], [], []
    cancellations = []
    unlink_calls = 0
    answer = "The verified quantity is 42."
    interrupted = ending != "completed"
    tokens = 4 if interrupted else 8

    class StageEvidence(FakeTool):
        async def execute_with_runtime(self, args, runtime):
            environments.append(runtime.environment)
            paths.append(Path(await runtime.environment.write_temp_file(
                "quantity=42\n", prefix="agent-evidence-",
            )))
            return "Temporary evidence staged."

    async def respond(request):
        received = json.loads(request.content)
        requests.append(received["model"])
        if any(message["role"] == "tool" for message in received["messages"]):
            if interrupted:
                answer_started.set()
                try:
                    await asyncio.Event().wait()
                finally:
                    answer_stopped.set()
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

    async def run():
        try:
            return await app.agent2(
                "Verify the inventory.", tools=[StageEvidence("stage_evidence")], artifacts=artifacts,
                trace=False, cleanup_timeout=4, budget=20_000, run_control=RunControl(on_event=observe),
                timeout=3 if ending == "deadline" else None,
            )
        except asyncio.CancelledError as exc:
            cancellations.append(exc.args)
            raise

    task = asyncio.create_task(run())
    try:
        if interrupted:
            await asyncio.wait_for(answer_started.wait(), 7)
            if ending == "caller":
                task.cancel("operator ended inventory verification")
        if outcome == "retry":
            assert await asyncio.to_thread(retry_entered.wait, 8)
            assert paths[0].read_text() == "quantity=42\n"
            assert events == []
            release_retry.set()
            if ending == "caller":
                with pytest.raises(asyncio.CancelledError):
                    await asyncio.wait_for(asyncio.shield(task), 10)
                assert cancellations == [("operator ended inventory verification",)]
            else:
                result = await asyncio.wait_for(asyncio.shield(task), 10)
                expected = ("stopped", "timeout", None, 4) if interrupted else ("completed", None, answer, 8)
                assert (result.status, result.reason, result.output, result.tokens) == expected
                assert result.metrics["execution_quiesced"] is True
            assert events == [(False, 2, tokens)]
        else:
            message = "quiescent terminal state" if interrupted else "cleanup or persistence"
            with pytest.raises(RunError, match=message) as failure:
                await asyncio.wait_for(asyncio.shield(task), 10)
            error = failure.value
            chain = []
            while error is not None:
                chain.append(error)
                error = error.__cause__
            if ending == "caller":
                cancellation = chain[-1]
                assert isinstance(cancellation, asyncio.CancelledError)
                assert cancellation.args == ("operator ended inventory verification",)
                assert any(str(failures[-1]) in note for note in cancellation.__notes__)
            else:
                assert chain[-1] is failures[-1]
            assert paths[0].read_text() == "quantity=42\n"
            assert events == []
        snapshot = app.read_session_snapshot(artifacts / "agent.json")
        assert unlink_calls == (3 if interrupted and outcome == "permanent" else 2)
        assert requests == ["gpt-4o", "gpt-4o"]
        if interrupted:
            assert answer_stopped.is_set()
            assert snapshot["messages"][-1]["role"] == "tool"
        else:
            assert snapshot["messages"][-1]["content"] == answer
        assert snapshot["session_state"]["used_tokens"] == tokens
    finally:
        release_retry.set()
        if not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        with monkeypatch.context() as scoped:
            scoped.setattr(_env_local, "unlink_regular_file_durable_at", unlink)
            for environment in environments:
                await environment.cleanup()
