from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path

import pytest

from opencollab import OpenCollab, RunError
from opencollab.adapters.env import LocalEnvironment
from opencollab.adapters.llm.client import LLMClient
from opencollab.adapters.storage import SessionStore
from opencollab.application.workflow import WorkflowBudgetExceeded
from tests.support.provider_sdk_http import completion_http_response, install_sdk_transport


@pytest.mark.parametrize("scene", ["normal", "during-close", "during-body", "return-on-cancel", "budget-stop"])
async def test_workflow_deadline_keeps_only_output_returned_before_timeout(tmp_path, monkeypatch, scene):
    closing = asyncio.Event()
    closed = asyncio.Event()
    release = asyncio.Event()
    body_returns = []
    original_close = LLMClient.close
    timeout = 1.0

    async def close(client):
        closing.set()
        await release.wait()
        await original_close(client)
        closed.set()

    async def measure(ctx, _inputs):
        answer = await ctx.agent("Measure the subtotal.", tools=[])
        assert answer == "Verified subtotal"
        if scene == "budget-stop":
            raise WorkflowBudgetExceeded("No budget for another measurement.")
        if scene in {"during-body", "return-on-cancel"}:
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                if scene == "during-body":
                    raise
                answer = "Only returned on cancellation"
        body_returns.append(answer)
        return {"measurement": answer}

    monkeypatch.setattr(LLMClient, "close", close)
    monkeypatch.setenv("OPENCOLLAB_API_USAGE_LOG", str(tmp_path / "usage.jsonl"))
    install_sdk_transport(monkeypatch, "openai", lambda request: completion_http_response(
        request, text="Verified subtotal", output_tokens=5,
    ))
    client = OpenCollab(
        tmp_path, model="offline-checker", provider="openai", api_key=tmp_path.name,
        base_url="https://fixture.invalid/v1", config={"wire_protocol": "chat_completions", "llm_stream_chat": False},
    )
    artifacts = tmp_path / "artifacts"
    task = asyncio.create_task(client.workflow(
        measure, artifacts=artifacts, trace=False, budget=80_000, timeout=timeout, cleanup_timeout=2,
    ))
    try:
        if scene in {"normal", "during-close", "budget-stop"}:
            await asyncio.wait_for(closing.wait(), timeout=2)
            assert body_returns == ([] if scene == "budget-stop" else ["Verified subtotal"])
        if scene in {"during-close", "budget-stop"}:
            await asyncio.sleep(timeout + 0.05)
        release.set()
        result = await asyncio.wait_for(task, timeout=3)
    finally:
        release.set()
        if not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    assert closed.is_set()
    manifest = json.loads((artifacts / "workflow.json").read_text())
    assert manifest["evidence_complete"] is True
    assert result.tokens == manifest["tokens_spent"] == 7
    assert result.status == ("completed" if scene == "normal" else "stopped")
    assert result.reason == (None if scene == "normal" else "timeout")
    assert (manifest["status"], manifest["reason"]) == (result.status, result.reason)
    if scene in {"normal", "during-close"}:
        assert result.output == {"measurement": "Verified subtotal"}
    else:
        assert body_returns == (["Only returned on cancellation"] if scene == "return-on-cancel" else [])
        assert result.output is None


@pytest.mark.parametrize(
    ("borrowed", "slow_write", "write_error", "slow_cleanup"),
    [
        (True, 1, None, False),
        (True, 1, "publication", False),
        (True, 1, "timeout-record", False),
        (False, 1, None, False),
        (False, 1, "publication", False),
        (False, 1, "timeout-record", False),
        (False, 2, None, False),
        (False, 2, "publication", False),
        (False, 2, "timeout-record", False),
        (False, 0, None, True),
        (False, 2, None, True),
    ],
)
async def test_workflow_deadline_during_manifest_publication(
    tmp_path, monkeypatch, borrowed, slow_write, write_error, slow_cleanup,
):
    artifacts = tmp_path / "artifacts"
    ledger = tmp_path / "usage.jsonl"
    environment = LocalEnvironment(str(tmp_path)) if borrowed else None
    original_save = SessionStore.save_manifest
    original_cleanup = LocalEnvironment.cleanup
    timeout = 1.0
    writes, requests, cleanup_calls = [], [], []
    message = "Inventory manifest could not be written."

    def save(store, path, manifest):
        if Path(path).name == "workflow.json":
            writes.append(manifest["status"])
            if len(writes) == slow_write:
                time.sleep(timeout + 0.04)
                if write_error == "publication":
                    raise OSError(message)
            elif manifest["status"] == "stopped" and write_error == "timeout-record":
                raise OSError(message)
        return original_save(store, path, manifest)

    def respond(request):
        requests.append(request)
        return completion_http_response(request, text="Verified inventory.", output_tokens=5)

    async def cleanup(environment):
        cleanup_calls.append(environment)
        if len(cleanup_calls) > 1:
            raise OSError("Environment cleanup cannot run twice.")
        if slow_cleanup:
            await asyncio.sleep(timeout + 0.04)
        await original_cleanup(environment)

    monkeypatch.setattr(SessionStore, "save_manifest", save)
    monkeypatch.setattr(LocalEnvironment, "cleanup", cleanup)
    monkeypatch.setenv("OPENCOLLAB_API_USAGE_LOG", str(ledger))
    install_sdk_transport(monkeypatch, "openai", respond)
    client = OpenCollab(
        tmp_path, model="inventory-fixture", provider="openai", api_key=__name__,
        base_url="https://fixture.invalid/v1", environment=environment,
        config={"wire_protocol": "chat_completions", "llm_stream_chat": False, "llm_max_retries": 0},
    )

    async def measure(ctx, _inputs):
        assert await ctx.agent("Measure the inventory.", tools=[]) == "Verified inventory."
        return {"inventory": 42}

    async def run():
        return await client.workflow(
            measure, artifacts=artifacts, trace=False, budget=80_000, timeout=timeout, cleanup_timeout=3,
        )

    manifest_path = artifacts / "workflow.json"
    try:
        if write_error is None:
            result = await run()
            expected = ("stopped", "timeout") if slow_write else ("completed", None)
            assert (result.status, result.reason) == expected
            assert (result.tokens, result.output) == (7, {"inventory": 42})
            manifest = json.loads(manifest_path.read_text())
            assert (manifest["status"], manifest["reason"]) == expected
            assert manifest["tokens_spent"] == 7
            assert manifest["evidence_complete"] is True
        else:
            with pytest.raises(RunError) as captured:
                await run()
            cause = captured.value.__cause__
            while cause is not None and not isinstance(cause, OSError):
                cause = cause.__cause__
            assert cause is not None and str(cause) == message
            if slow_write == 1 and write_error == "publication":
                assert not manifest_path.exists()
            else:
                manifest = json.loads(manifest_path.read_text())
                assert manifest["evidence_complete"] is False
                assert manifest["tokens_spent"] == 7
    finally:
        if environment is not None:
            await original_cleanup(environment)

    assert len(cleanup_calls) == (0 if borrowed else 1)
    assert len(requests) == 1
    assert [json.loads(line)["usage"]["total_tokens"] for line in ledger.read_text().splitlines()] == [7]
    snapshot, = artifacts.glob("[0-9]*.json")
    assert client.read_session_snapshot(snapshot)["session_state"]["used_tokens"] == 7


async def test_operator_cancellation_keeps_its_cause_in_saved_manifest(tmp_path):
    started = asyncio.Event()
    artifacts = tmp_path / "artifacts"
    cancellation_args = []

    async def pause(_ctx, _inputs):
        started.set()
        await asyncio.Event().wait()

    async def run():
        try:
            await OpenCollab(tmp_path).workflow(pause, artifacts=artifacts, timeout=10, trace=False)
        except asyncio.CancelledError as cancelled:
            cancellation_args.append(cancelled.args)
            raise

    task = asyncio.create_task(run())
    message = "workflow wall-clock deadline expired"
    try:
        await asyncio.wait_for(started.wait(), timeout=5)
        task.cancel(message)
        with pytest.raises(asyncio.CancelledError):
            await task
    finally:
        if not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    manifest = json.loads((artifacts / "workflow.json").read_text())
    assert cancellation_args == [(message,)]
    assert (manifest["status"], manifest["reason"]) == ("stopped", "cancelled")
    assert manifest["evidence_complete"] is True
