from __future__ import annotations

import asyncio
import json
import threading
import time

import pytest

from opencollab import OpenCollab
from opencollab.application.run_control import BudgetDecision, RunControl
from opencollab.application.session import Session
from opencollab.bootstrap import _workflow_runtime_session as runtime_session
from opencollab.tools import builtin_tools
from tests.support.provider_sdk_http import completion_http_response, http_response, install_sdk_transport
from tests.support.worktree_delivery_support import make_repo


@pytest.mark.parametrize("case", ["role-budget", "workflow-budget", "usage", "terminal"])
async def test_workflow_role_observes_wall_deadline_without_artifacts(tmp_path, monkeypatch, case):
    answer = "The recorded inventory is 42."
    calls, callbacks, stages = [], [], []
    ledger = tmp_path / "usage.jsonl"

    def respond(request):
        calls.append(request.url.path)
        return completion_http_response(request, text=answer, output_tokens=5)

    def decide(snapshot):
        if snapshot.reason == "precheck":
            callbacks.append("budget")
            time.sleep(0.9)
        return BudgetDecision(soft_budget_tokens=snapshot.soft_budget_tokens)

    def observe(event):
        if event.type == ("session_stopped" if case == "terminal" else "usage"):
            callbacks.append(event.type)
            time.sleep(0.9)

    async def flow(ctx, _inputs):
        control = RunControl(decide_budget=decide) if case.endswith("-budget") else RunControl(on_event=observe)
        stage = await ctx.agent_run(
            "Record the inventory.", tools=[], budget=12_000,
            timeout=2 if case == "workflow-budget" else 0.7, run_control=control,
        )
        stages.append(stage)
        return stage.output

    monkeypatch.setenv("OPENCOLLAB_API_USAGE_LOG", str(ledger))
    install_sdk_transport(monkeypatch, "openai", respond)
    app = OpenCollab(
        tmp_path, provider="openai", model="gpt-4o", api_key=__name__,
        base_url="https://fixture.invalid/v1",
        config={"wire_protocol": "chat_completions", "llm_stream_chat": False, "llm_max_retries": 0},
    )
    result = await app.workflow(
        flow, budget=20_000, trace=False, timeout=0.7 if case == "workflow-budget" else 4,
    )

    if case == "workflow-budget":
        assert (result.status, result.reason, result.output, result.tokens) == ("stopped", "timeout", None, 0)
    else:
        stage, = stages
        assert (stage.status, stage.reason) == ("stopped", "timeout")
        assert stage.cleanup_complete and stage.workspace_ready
        assert result.ok
        assert stage.output == result.output == (answer if case == "terminal" else None)
        assert stage.tokens == result.tokens == (0 if case == "role-budget" else 7)
    if case.endswith("-budget"):
        assert callbacks == ["budget"]
        assert calls == [] and not ledger.exists()
    else:
        assert callbacks == ["session_stopped" if case == "terminal" else "usage"]
        assert calls == ["/v1/chat/completions"]
        row, = [json.loads(line) for line in ledger.read_text().splitlines()]
        assert (row["status"], row["usage"]["total_tokens"]) == ("success", 7)


@pytest.mark.parametrize(("entry", "scene"), [
    ("text", "fast"), ("text", "checkpoint"), ("text", "late"),
    ("candidate", "fast"), ("candidate", "checkpoint"), ("candidate", "late"),
    ("scout", "fast"), ("scout", "checkpoint"),
    ("text", "observer"), ("candidate", "observer"), ("scout", "observer"),
    ("candidate", "truncated_observer"),
])
async def test_workflow_delivers_reports_accepted_before_the_deadline(tmp_path, monkeypatch, entry, scene):
    workspace = make_repo(tmp_path / "workspace")
    artifacts = tmp_path / "artifacts"
    answer = "I recorded all 42 inventory items."
    contents = "COUNT = 42\n"
    checkpoint, release = threading.Event(), threading.Event()
    event_seen = asyncio.Event()
    late = scene == "late"
    truncated = scene == "truncated_observer"
    hold_observer = scene in {"observer", "truncated_observer"}
    requests = []
    save = Session.save

    def wait_to_save(session, path):
        if scene == "checkpoint" and session.phase.value == "done" and not checkpoint.is_set():
            assert session.messages[-1]["content"] == answer
            checkpoint.set()
            assert release.wait(8)
        return save(session, path)

    if hold_observer:
        build = runtime_session.build_session

        def watch_terminal_step(**kwargs):
            session = build(**kwargs)

            async def observe(event):
                phase = "stopped" if truncated else "done"
                if event.type == "step_end" and session.phase.value == phase:
                    event_seen.set()
                    await asyncio.Future()

            session.event_bus.subscribe(observe)
            return session

        monkeypatch.setattr(runtime_session, "build_session", watch_terminal_step)

    async def respond(request):
        messages = json.loads(request.content)["messages"]
        if any(message["role"] == "tool" for message in messages):
            requests.append("report")
            if late:
                try:
                    await asyncio.Future()
                except asyncio.CancelledError:
                    requests.append("late completion")
            response = completion_http_response(request, text=answer, output_tokens=5)
            if truncated:
                payload = response.json()
                payload["choices"][0]["finish_reason"] = "length"
                return http_response(request, 200, json=payload)
            return response
        requests.append("write")
        response = completion_http_response(request).json()
        response["choices"][0]["finish_reason"] = "tool_calls"
        response["choices"][0]["message"].update(content=None, tool_calls=[{
            "id": "record-count", "type": "function", "function": {
                "name": "file_write", "arguments": json.dumps({
                    "path": "inventory.py", "mode": "create", "content": contents,
                }),
            },
        }])
        return http_response(request, 200, json=response)

    monkeypatch.setattr(Session, "save", wait_to_save)
    install_sdk_transport(monkeypatch, "openai", respond)
    monkeypatch.setenv("OPENCOLLAB_BUDGET_NUDGE_MODE", "off")
    monkeypatch.setenv("OPENCOLLAB_WRITE_NUDGE_MODE", "off")
    monkeypatch.setenv("OPENCOLLAB_API_USAGE_LOG", str(tmp_path / "usage.jsonl"))
    app = OpenCollab(
        workspace, provider="openai", model="gpt-4o", api_key=tmp_path.name,
        base_url="https://fixture.invalid/v1",
        config={"wire_protocol": "chat_completions", "llm_stream_chat": False, "llm_max_retries": 0},
    )

    async def flow(ctx, _args):
        tools = builtin_tools("file_write", headless=True)
        if entry == "candidate":
            candidate = await ctx.candidate_agent("Record the inventory.", label="inventory", tools=tools, timeout=2)
            assert "+COUNT = 42" in candidate.diff and not candidate.lifecycle_errors
            await ctx.adopt_candidate(candidate)
            return candidate.output
        options = {"enforcement_strength": "needs-enforcement", "commit_reserve": 100} if entry == "scout" else {}
        return await ctx.agent("Record the inventory.", label="inventory", tools=tools, timeout=2, **options)

    async def release_after_deadline():
        assert await asyncio.to_thread(checkpoint.wait, 7)
        await asyncio.sleep(2.1)
        release.set()

    timer = asyncio.create_task(release_after_deadline()) if scene == "checkpoint" else None
    try:
        result = await app.workflow(
            flow, budget=20_000, artifacts=artifacts, trace=True, timeout=18, cleanup_timeout=4,
        )
        if timer is not None:
            await timer
    finally:
        release.set()
        if timer is not None and not timer.done():
            timer.cancel()
            await asyncio.gather(timer, return_exceptions=True)
    (snapshot_path,) = artifacts.glob("*_inventory.json")
    snapshot = app.read_session_snapshot(snapshot_path)
    assert event_seen.is_set() is hold_observer
    assert (workspace / "inventory.py").read_text() == contents
    assert requests == (["write", "report", "late completion"] if late else ["write", "report"])
    assert result.ok and result.tokens == snapshot["session_state"]["used_tokens"] == 11
    if late:
        assert snapshot["messages"][-1]["role"] == "tool"
    else:
        assert [message["content"] for message in snapshot["messages"]
                if message["role"] == "assistant" and message.get("content")] == [answer]
    trace = (artifacts / "orchestration.jsonl").read_text()
    assert ("timed out (inventory)" in trace) == (scene != "fast")
    assert result.output == (None if late else answer)


@pytest.mark.parametrize("scene", ["slow-cleanup", "settled-cleanup", "late-answer"])
async def test_controlled_role_keeps_accepted_report_during_cleanup(tmp_path, monkeypatch, scene):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    artifacts = tmp_path / "artifacts"
    answer = "The inventory contains 42 items."
    accepted = asyncio.Event()
    observer_done = asyncio.Event()
    release_observer = asyncio.Event()
    requests = []
    build = runtime_session.build_session

    def observe_session(**kwargs):
        session = build(**kwargs)

        async def observe(event):
            if event.type != "step_end" or session.phase.value != "done" or scene == "late-answer":
                return
            accepted.set()
            try:
                await asyncio.Future()
            except asyncio.CancelledError:
                if scene == "slow-cleanup":
                    await release_observer.wait()
                observer_done.set()

        session.event_bus.subscribe(observe)
        return session

    async def respond(request):
        requests.append(json.loads(request.content)["model"])
        if scene == "late-answer":
            try:
                await asyncio.Future()
            except asyncio.CancelledError:
                await asyncio.sleep(0.02)
        return completion_http_response(request, text=answer, output_tokens=5)

    monkeypatch.setattr(runtime_session, "build_session", observe_session)
    monkeypatch.setenv("OPENCOLLAB_BUDGET_NUDGE_MODE", "off")
    monkeypatch.setenv("OPENCOLLAB_WRITE_NUDGE_MODE", "off")
    monkeypatch.setenv("OPENCOLLAB_API_USAGE_LOG", str(tmp_path / "usage.jsonl"))
    install_sdk_transport(monkeypatch, "openai", respond)

    async def flow(ctx, _args):
        slow = scene == "slow-cleanup"
        try:
            result = await ctx.agent_run(
                "Count inventory.", label="report", tools=[], timeout=0.8,
                cleanup_timeout=0.15 if slow else 2,
            )
            assert result.output == (None if scene == "late-answer" else answer)
            assert result.tokens == 7
            assert result.cleanup_complete is (not slow)
            assert result.workspace_ready is (not slow)
            assert result.status == ("failed" if slow else "stopped")
            assert result.reason == ("cleanup incomplete" if slow else "timeout")
            if slow:
                assert not observer_done.is_set()
        finally:
            release_observer.set()
        await ctx.wait_for_pending_cleanup()
        return result

    app = OpenCollab(
        workspace, provider="openai", model="offline-model", api_key=tmp_path.name,
        base_url="https://fixture.invalid/v1",
        config={"wire_protocol": "chat_completions", "llm_stream_chat": False, "llm_max_retries": 0},
    )
    result = await app.workflow(flow, budget=20_000, artifacts=artifacts, trace=False, timeout=8)
    assert result.ok and result.tokens == 7 and requests == ["offline-model"]
    assert accepted.is_set() is (scene != "late-answer")
    assert observer_done.is_set() is (scene != "late-answer")
    if accepted.is_set():
        snapshot_path, = artifacts.glob("*_report.json")
        snapshot = app.read_session_snapshot(snapshot_path)
        assert any(message.get("content") == answer for message in snapshot["messages"])
