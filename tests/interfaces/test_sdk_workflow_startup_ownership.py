from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest

from opencollab import OpenCollab
from opencollab.adapters.env import LocalEnvironment
from opencollab.adapters.llm.types import LLMResponse, Usage
from opencollab.adapters.tools.base import Tool
from opencollab.adapters.worktree_pool import WorktreePool
from opencollab.application.async_timeout import await_owned_operation
from opencollab.application.run_control import RunControl
from tests.interfaces.test_session_isolation import _repo
from tests.support.provider_sdk_http import completion_http_response, http_response, install_sdk_transport


@pytest.mark.parametrize("stop,borrow_source,entry,completed_first", [
    ("none", False, "managed", False),
    ("stage", False, "managed", False),
    ("deadline", False, "managed", False),
    ("caller", False, "managed", False),
    ("caller", True, "managed", False),
    ("stage", False, "plain", False),
    ("stage", False, "enforced", False),
    ("stage", False, "schema", False),
    ("deadline", False, "managed", True),
    ("deadline", True, "managed", True),
    ("caller", True, "managed", True),
])
async def test_workflow_retains_ownership_while_an_isolated_agent_is_starting(
    tmp_path, monkeypatch, stop, borrow_source, entry, completed_first,
):
    workspace = tmp_path / "source"
    workspace.mkdir()
    _repo(workspace, dirty=False)
    entered, continue_setup, setup_finished, pool_released, stage_finished, return_stage = (
        asyncio.Event() for _ in range(6)
    )
    setup_state = {}
    requests = []
    stages = []
    cancellations = []

    class InventoryModel:
        def context_window(self):
            return 100_000

        async def complete(self, messages, **kwargs):
            requests.append(messages)
            return LLMResponse(content="Inventory verified.", usage=Usage(3, 2), finish_reason="stop")

    class DelayedWorktreePool(WorktreePool):
        async def acquire(self, role, *, source=None):
            async def configure_checkout():
                env = await super(DelayedWorktreePool, self).acquire(role, source=source)
                setup_state.update(env=env, source=source)
                entered.set()
                await continue_setup.wait()
                try:
                    setup_state["source_text"] = await source.read_file("seed.txt")
                    setup_state["checkout_text"] = await env.read_file("seed.txt")
                finally:
                    setup_finished.set()
                return env

            return await await_owned_operation(configure_checkout(), propagate_cancellation=not borrow_source)

        async def release(self):
            await super().release()
            pool_released.set()

    def provider(**options):
        return DelayedWorktreePool(use_worktrees=True, **options)

    async def flow(ctx, _):
        if completed_first:
            assert await ctx.agent("Check the initial inventory.", tools=[], budget=7_000) == "Inventory verified."
        options = dict(label="verifier", tools=[], isolation="inventory", budget=15_000,
                       timeout=.9 if stop == "stage" else 5)
        if entry == "managed":
            stage = await ctx.agent_run("Check the inventory.", cleanup_timeout=.06, **options)
        else:
            if entry == "enforced":
                options["enforcement_strength"] = "needs-enforcement"
            if entry == "schema":
                options["schema"] = {"type": "object", "properties": {"verified": {"type": "boolean"}}}
            stage = await ctx.agent("Check the inventory.", **options)
        stages.append(stage)
        stage_finished.set()
        await return_stage.wait()
        return stage.output if entry == "managed" else stage

    monkeypatch.setenv("OPENCOLLAB_API_USAGE_LOG", str(tmp_path / "usage.jsonl"))
    borrowed = LocalEnvironment(str(workspace)) if borrow_source else None
    client = OpenCollab(
        workspace, model="gpt-4o", environment=borrowed, environment_providers={"inventory": provider},
    )
    artifacts = tmp_path / "artifacts"
    if stop == "none":
        continue_setup.set()
        return_stage.set()
    async def run():
        try:
            return await client.workflow(
                flow, llm=InventoryModel(), budget=30_000, limit_mode="explicit", artifacts=artifacts,
                trace=False, timeout=1.6 if stop == "deadline" else None,
                cleanup_timeout=.08 if stop in {"deadline", "caller"} else 1.0,
            )
        except asyncio.CancelledError as exc:
            cancellations.append(exc.args)
            raise

    operation = asyncio.create_task(run())
    try:
        await asyncio.wait_for(entered.wait(), 5)
        checkout = Path(setup_state["env"].workspace)
        source = setup_state["source"]
        if stop == "stage":
            await asyncio.wait_for(stage_finished.wait(), 3)
            stage, = stages
            if entry == "managed":
                assert (stage.status, stage.reason, stage.output, stage.tokens) == ("stopped", "timeout", None, 0)
                assert not stage.cleanup_complete and not stage.workspace_ready
            else:
                assert stage is None
        elif stop == "caller":
            operation.cancel("caller stopped worktree preparation")
            done, _ = await asyncio.wait({operation}, timeout=3)
            assert operation in done
            with pytest.raises(asyncio.CancelledError):
                await operation
            assert cancellations == [("caller stopped worktree preparation",)]
        else:
            result = await asyncio.wait_for(asyncio.shield(operation), 3)
            if stop == "deadline":
                assert (result.status, result.reason, result.output) == ("stopped", "timeout", None)
                assert result.tokens == (5 if completed_first else 0)
                assert result.metrics["execution_quiesced"] is False
            else:
                assert (result.status, result.output, result.tokens) == ("completed", "Inventory verified.", 5)

        manifest = artifacts / "workflow.json"
        if stop != "none":
            assert not setup_finished.is_set() and not pool_released.is_set()
            assert checkout.is_dir() and not source.revoked
            assert len(requests) == int(completed_first)
        if stop in {"deadline", "caller"}:
            snapshot = json.loads(manifest.read_text())
            assert (snapshot["status"], snapshot["reason"]) == (
                "stopped", "timeout" if stop == "deadline" else "cancelled",
            )
            assert snapshot["sessions"] == int(completed_first)
            assert snapshot["tokens_spent"] == (5 if completed_first else 0)
            assert snapshot["evidence_complete"] is False
            if completed_first:
                transcript, = artifacts.glob("[0-9]*.json")
                saved_session = client.read_session_snapshot(transcript)
                assert saved_session["session_state"]["used_tokens"] == 5
                assert saved_session["messages"][-1]["content"] == "Inventory verified."
        continue_setup.set()
        await asyncio.wait_for(setup_finished.wait(), 3)
        assert setup_state["source_text"] == setup_state["checkout_text"] == "initial"
        if stop == "stage":
            return_stage.set()
            result = await asyncio.wait_for(operation, 3)
            assert (result.status, result.output, result.tokens) == ("completed", None, 0)
        await asyncio.wait_for(pool_released.wait(), 3)
        assert not checkout.exists()
        if borrowed is not None:
            assert source is borrowed and await borrowed.read_file("seed.txt") == "initial"
        if stop in {"none", "stage"}:
            saved = json.loads(manifest.read_text())
            assert saved["evidence_complete"] is True
            assert saved["status"] == "completed"
            assert saved["sessions"] == (1 if stop == "none" else 0)
        assert len(requests) == int(stop == "none" or completed_first)
    finally:
        continue_setup.set()
        return_stage.set()
        await asyncio.gather(operation, return_exceptions=True)
        if entered.is_set():
            await asyncio.wait_for(pool_released.wait(), 5)
        if borrowed is not None:
            await borrowed.cleanup()


@pytest.mark.parametrize("borrow_source,isolated", [
    pytest.param(False, True, id="owned-source"),
    pytest.param(True, True, id="borrowed-source-owned-checkout"),
    pytest.param(True, False, id="borrowed-source-shared-tool"),
])
async def test_workflow_stop_settles_checkout_with_borrowed_source(tmp_path, monkeypatch, borrow_source, isolated):
    workspace = tmp_path / "source"
    workspace.mkdir()
    _repo(workspace, dirty=False)
    started, release_reader, reader_finished, pool_released = (asyncio.Event() for _ in range(4))
    requests, checkout_aborts, cancellations = [], [], []
    checkout = None

    class Pool(WorktreePool):
        async def acquire(self, role, *, source=None):
            nonlocal checkout
            environment = await super().acquire(role, source=source)
            checkout = Path(environment.workspace)
            abort = environment.abort

            async def stop_checkout():
                checkout_aborts.append(checkout)
                release_reader.set()
                await abort()

            environment.abort = stop_checkout
            return environment

        async def release(self):
            await super().release()
            pool_released.set()

    class Inventory(Tool):
        name = "wait_for_inventory"
        description = "Wait for the inventory reader to close."
        parameters = {"type": "object", "properties": {}}

        async def execute_with_runtime(self, params, runtime):
            started.set()
            try:
                while not release_reader.is_set():
                    try:
                        await release_reader.wait()
                    except asyncio.CancelledError:
                        if not isolated:
                            raise
                return "Inventory reader closed."
            finally:
                reader_finished.set()

    def respond(request):
        body = json.loads(request.content)
        requests.append(body["model"])
        response = completion_http_response(request, text="Inventory processed.").json()
        if body.get("tools"):
            response["choices"][0].update(
                finish_reason="tool_calls",
                message={"role": "assistant", "content": None, "tool_calls": [{
                    "id": "inventory-read", "type": "function",
                    "function": {"name": "wait_for_inventory", "arguments": "{}"},
                }]},
            )
        return http_response(request, 200, json=response)

    usage = tmp_path / "usage.jsonl"
    monkeypatch.setenv("OPENCOLLAB_API_USAGE_LOG", str(usage))
    monkeypatch.setenv("OPENCOLLAB_WRITE_NUDGE_MODE", "off")
    monkeypatch.setenv("OPENCOLLAB_BUDGET_NUDGE_MODE", "off")
    install_sdk_transport(monkeypatch, "openai", respond)
    borrowed = LocalEnvironment(str(workspace)) if borrow_source else None
    client = OpenCollab(
        workspace, provider="openai", model="inventory-fixture", api_key=tmp_path.name,
        base_url="https://fixture.invalid/v1",
        environment=borrowed, environment_providers={"inventory": lambda **kw: Pool(use_worktrees=True, **kw)},
        config={"wire_protocol": "chat_completions", "llm_stream_chat": False, "llm_max_retries": 0},
    )
    artifacts = tmp_path / "artifacts"

    async def flow(ctx, _inputs):
        if borrow_source and isolated:
            assert await ctx.agent("Check the borrowed workspace.", tools=[], budget=5_000) == "Inventory processed."
        return await ctx.agent_run(
            "Read the inventory.", tools=[Inventory()],
            isolation="inventory" if isolated else "shared", budget=10_000,
            run_control=RunControl(tool_cancellation_cleanup_timeout=4), cleanup_timeout=0.5,
        )

    async def run():
        try:
            await client.workflow(
                flow, artifacts=artifacts, trace=False, budget=20_000, limit_mode="explicit", cleanup_timeout=0.75,
            )
        except asyncio.CancelledError as exc:
            cancellations.append(exc.args)
            raise

    operation = asyncio.create_task(run())
    try:
        await asyncio.wait_for(started.wait(), 6)
        operation.cancel("inventory operation cancelled")
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(asyncio.shield(operation), 8)
        assert cancellations == [("inventory operation cancelled",)]
        assert reader_finished.is_set()
        if isolated:
            assert checkout is not None and checkout_aborts == [checkout]
            assert pool_released.is_set() and not checkout.exists()
        else:
            assert not checkout_aborts
        if borrowed is not None:
            assert not borrowed.revoked and await borrowed.read_file("seed.txt") == "initial"
        call_count = 2 if borrow_source and isolated else 1
        assert requests == ["inventory-fixture"] * call_count
        ledger = [json.loads(line)["usage"]["total_tokens"] for line in usage.read_text().splitlines()]
        assert ledger == [4] * call_count
        saved = json.loads((artifacts / "workflow.json").read_text())
        assert (saved["status"], saved["reason"]) == ("stopped", "cancelled")
        assert saved["evidence_complete"] and saved["tokens_spent"] == sum(ledger)
    finally:
        release_reader.set()
        if not operation.done():
            operation.cancel()
        await asyncio.gather(operation, return_exceptions=True)
        if checkout is not None:
            await asyncio.wait_for(pool_released.wait(), 6)
        if borrowed is not None:
            await borrowed.cleanup()
