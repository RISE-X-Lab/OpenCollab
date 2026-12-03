"""A paid continuation uses a committed tool receipt."""

from __future__ import annotations

import asyncio
import errno
import json
import threading

import pytest

from opencollab import OpenCollab
from opencollab.adapters.storage import SessionStore
from opencollab.adapters.tools.base import Tool
from opencollab.application.event_bus import EventBus
from opencollab.application.scheduler import Scheduler
from opencollab.application.tool_execution_runtime import DeferredCall
from opencollab.bootstrap import build_session, load_session
from opencollab.domain.agent import Agent
from opencollab.domain.session import SessionPhase
from opencollab.environments import local_environment
from tests.support.provider_sdk_http import completion_http_response, http_response, install_sdk_transport
from tests.support.session_characterization_test_support import fake_worktree_pool


class RecordInventory(Tool):
    name = "record_inventory"
    description = "Append the accepted inventory item."
    parameters = {"type": "object", "properties": {}}

    async def execute_with_runtime(self, params, runtime):
        prior = await runtime.environment.read_file("receipt.txt")
        await runtime.environment.write_file("receipt.txt", prior + "stock-42\n")
        return "recorded stock-42"


class DeferredInventory(RecordInventory):
    name = "spawn_agent"

    async def execute_with_runtime(self, params, runtime):
        await super().execute_with_runtime(params, runtime)
        return DeferredCall(7)


@pytest.mark.parametrize("mode", ["held", "disabled", "error", "cancel", "deadline", "deferred"])
async def test_tool_receipt_is_saved_before_the_next_native_request(tmp_path, monkeypatch, mode):
    snapshot = tmp_path / "session.json"
    usage_log = tmp_path / "usage.jsonl"
    receipt = tmp_path / "receipt.txt"
    receipt.touch()
    tool = DeferredInventory() if mode == "deferred" else RecordInventory()
    expected_receipt = "recorded stock-42"
    requests, observed_snapshots, attempted_checkpoints = [], [], []
    checkpoint_entered, release_checkpoint = threading.Event(), threading.Event()
    release_observer = asyncio.Event()
    problem = OSError(errno.ENOSPC, "inventory checkpoint is out of space")
    append = SessionStore.append_snapshot_delta
    running = deadline = None

    class Observer:
        owner = None

        @property
        def pending_tasks(self):
            return () if self.owner is None else (self.owner,)

        async def emit(self, event):
            if mode in {"held", "deferred"} and event.type == "step_end" and self.owner is None:
                self.owner = asyncio.create_task(release_observer.wait())

    observer = Observer()

    def controlled_append(store, *args, **kwargs):
        if (
            kwargs["meta"]["session_state"]["phase"] == "autosaving"
            and any(row.get("tool_call_id") == "record" for row in kwargs["messages"])
        ):
            attempted_checkpoints.append(kwargs["sequence"])
            if len(attempted_checkpoints) == 1:
                checkpoint_entered.set()
                if mode == "error":
                    raise problem
                assert release_checkpoint.wait(10)
        return append(store, *args, **kwargs)

    def provider(request):
        messages = json.loads(request.content)["messages"]
        requests.append(messages)
        if len(requests) == 1:
            payload = completion_http_response(request).json()
            choice, = payload["choices"]
            choice["finish_reason"] = "tool_calls"
            choice["message"].update(content=None, tool_calls=[{
                "id": "record", "type": "function", "function": {"name": tool.name, "arguments": "{}"},
            }])
            return http_response(request, 200, json=payload)
        if snapshot.exists():
            observed_snapshots.append(OpenCollab.read_session_snapshot(snapshot))
        assert [row["content"] for row in messages if row.get("tool_call_id") == "record"] == [expected_receipt]
        if mode in {"held", "deferred"}:
            assert observer.owner is not None and not observer.owner.done()
        return completion_http_response(request, text="Inventory recorded.")

    monkeypatch.setattr(SessionStore, "append_snapshot_delta", controlled_append)
    monkeypatch.setenv("OPENCOLLAB_API_USAGE_LOG", str(usage_log))
    monkeypatch.setenv("OPENCOLLAB_BUDGET_NUDGE_MODE", "off")
    monkeypatch.setenv("OPENCOLLAB_WRITE_NUDGE_MODE", "off")
    install_sdk_transport(monkeypatch, "openai", provider)
    agent = Agent(
        name="recorder", system_prompt="Record and report the inventory item.",
        model="gpt-4o", provider="openai", api_key=tmp_path.name, base_url="https://fixture.invalid/v1",
        wire_protocol="chat_completions", tools=[tool],
    )
    environment = local_environment(tmp_path)
    session = build_session(
        agent=agent, env=environment, event_sink=observer,
        auto_save_path=None if mode == "disabled" else str(snapshot), max_budget_tokens=30_000,
    )
    try:
        await session.add_user_message("Record stock-42 once and report completion.")
        if mode == "deferred":
            await session.run_loop()
            assert session.phase is SessionPhase.AWAITING_EVENTS
            session.state.pending_events.fill("record", result=expected_receipt)
            session.state.append_queued_external_user_turn("Also report the count.", defer=True)
            session.state.pending_step_latency = None
        running = asyncio.create_task(session.run_loop())
        if mode == "disabled":
            assert await asyncio.wait_for(running, 5) == "Inventory recorded."
            assert not snapshot.exists()
            assert attempted_checkpoints == []
        elif mode == "error":
            with pytest.raises(RuntimeError, match="completed tool step could not be persisted") as raised:
                await asyncio.wait_for(running, 5)
            assert raised.value.__cause__ is problem
            assert len(requests) == 1 and session.used_tokens == 4
        else:
            assert await asyncio.to_thread(checkpoint_entered.wait, 5)
            await asyncio.wait({running}, timeout=0.1)
            assert len(requests) == 1
            if mode == "cancel":
                running.cancel()
                await asyncio.sleep(0)
            elif mode == "deadline":
                deadline = asyncio.create_task(asyncio.wait_for(running, 0.05))
                await asyncio.wait({deadline}, timeout=0.1)
            release_checkpoint.set()
            if mode == "deadline":
                with pytest.raises(asyncio.TimeoutError):
                    await deadline
                assert len(requests) == 1 and session.used_tokens == 4
            elif mode == "cancel":
                with pytest.raises(asyncio.CancelledError):
                    await running
                assert len(requests) == 1 and session.used_tokens == 4
            else:
                assert await asyncio.wait_for(running, 5) == "Inventory recorded."
                before_followup, = observed_snapshots
                assert before_followup["session_state"]["used_tokens"] == 4
                results = [row["content"] for row in before_followup["messages"] if row["role"] == "tool"]
                assert results == [expected_receipt]
                assert session.used_tokens == 8
            assert len(attempted_checkpoints) == 1
        assert receipt.read_text() == "stock-42\n"
        ledger = [json.loads(line) for line in usage_log.read_text().splitlines()]
        assert sum((row.get("usage") or {}).get("total_tokens", 0) for row in ledger) == session.used_tokens
    finally:
        release_checkpoint.set()
        release_observer.set()
        tasks = [task for task in (running, deadline, observer.owner) if task is not None]
        if running is not None and not running.done():
            running.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await session.aclose()
        await environment.cleanup()


@pytest.mark.parametrize("exported", [False, True])
async def test_durable_tool_receipt_resumes_after_step_save_failure(tmp_path, monkeypatch, exported):
    path, receipt, usage_log = (tmp_path / name for name in ("session.json", "receipt.txt", "usage.jsonl"))
    receipt.touch()
    requests = []
    prior, current, followup = "Save the project name.", "Record the inventory item.", "What is the project name?"
    first_answer, inventory_answer, followup_answer = "Orchard.", "Item stock-42 recorded.", "The project is Orchard."
    problem = OSError(errno.EIO, "inventory journal unavailable")
    append = SessionStore.append_snapshot_delta
    failed = False

    def fail_once(store, filename, **kwargs):
        nonlocal failed
        if not failed and kwargs["meta"]["session_state"]["phase"] == "autosaving" and any(
            row.get("tool_call_id") == "inventory" for row in kwargs["messages"]
        ):
            failed = True
            raise problem
        return append(store, filename, **kwargs)

    def provider(request):
        messages = json.loads(request.content)["messages"]
        requests.append(messages)
        last = messages[-1]
        if last["content"] == current:
            payload = completion_http_response(request).json()
            choice, = payload["choices"]
            choice["finish_reason"] = "tool_calls"
            choice["message"].update(content=None, tool_calls=[{
                "id": "inventory", "type": "function", "function": {"name": "record_inventory", "arguments": "{}"},
            }])
            return http_response(request, 200, json=payload)
        replies = {prior: first_answer, followup: followup_answer, "recorded stock-42": inventory_answer}
        return completion_http_response(request, text=replies[last["content"]])

    monkeypatch.setattr(SessionStore, "append_snapshot_delta", fail_once)
    monkeypatch.setenv("OPENCOLLAB_API_USAGE_LOG", str(usage_log))
    monkeypatch.setenv("OPENCOLLAB_BUDGET_NUDGE_MODE", "off")
    monkeypatch.setenv("OPENCOLLAB_WRITE_NUDGE_MODE", "off")
    install_sdk_transport(monkeypatch, "openai", provider)
    env = local_environment(tmp_path)
    agent = Agent(
        name="inventory", system_prompt="Record and report the inventory.", model="gpt-4o",
        provider="openai", api_key=tmp_path.name, base_url="https://fixture.invalid/v1",
        tools=[RecordInventory()], wire_protocol="chat_completions",
    )
    options = {"agent": agent, "env": env, "aid": 0, "max_budget_tokens": 30_000}
    source = build_session(**options, auto_save_path=str(path))
    restored = scheduler = None
    try:
        await source.add_user_message(prior)
        assert await source.run_loop() == first_answer
        await source.add_user_message(current)
        with pytest.raises(RuntimeError, match="completed tool step could not be persisted") as raised:
            await source.run_loop()
        assert raised.value.__cause__ is problem
        tool_receipt = {"role": "tool", "tool_call_id": "inventory", "content": "recorded stock-42"}
        saved = OpenCollab.read_session_snapshot(path)
        assert saved["session_state"]["phase"] == "error"
        assert len(requests) == 2 and saved["session_state"]["used_tokens"] == 8
        assert {key: saved["messages"][-1][key] for key in tool_receipt} == tool_receipt
        if exported:
            backup = tmp_path / "backup.json"
            source.save(str(backup))
        await source.aclose()

        if exported:
            path = tmp_path / "restored.json"
            restored = build_session(**options, auto_save_path=str(path))
            restored.restore(str(backup))
        else:
            restored = load_session(str(path), **options, auto_save_path=str(path))
        scheduler = Scheduler(session_factory=object(), worktree_pool=fake_worktree_pool(), event_sink=EventBus())
        scheduler.register_lead(restored)
        assert await scheduler.run(followup) == followup_answer
        assert await restored.run_loop() == followup_answer
        assert len(requests) == 4
        assert requests[2][-1] == tool_receipt
        assert requests[3][-2:] == [
            {"role": "assistant", "content": inventory_answer}, {"role": "user", "content": followup},
        ]
        final = OpenCollab.read_session_snapshot(path)
        assert [row["content"] for row in final["messages"][-3:]] == [inventory_answer, followup, followup_answer]
        assert final["session_state"]["step_count"] == 4
        ledger = [json.loads(line)["usage"]["total_tokens"] for line in usage_log.read_text().splitlines()]
        assert final["session_state"]["used_tokens"] == sum(ledger) == 16
        assert receipt.read_text() == "stock-42\n"
    finally:
        if scheduler is not None:
            await scheduler.cleanup()
        if restored is not None:
            await restored.aclose()
        await source.aclose()
        await env.cleanup()
