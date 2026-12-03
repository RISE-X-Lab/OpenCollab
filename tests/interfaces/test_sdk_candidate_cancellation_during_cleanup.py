from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest

from opencollab import OpenCollab
from opencollab.adapters.candidate_workspace import EnvCandidateWorkspace
from opencollab.adapters.env import LocalEnvironment
from opencollab.adapters.llm.types import LLMResponse, Usage
from opencollab.adapters.tools.base import Tool
from opencollab.application.async_timeout import await_owned_operation
from opencollab.application.run_control import RunControl
from opencollab.application.workflow_candidates import CandidateCaptureError
from opencollab.tools import builtin_tools
from tests.support.provider_sdk_http import completion_http_response, http_response, install_sdk_transport
from tests.support.session_run_test_support import tool_call
from tests.workflows.test_workflow_candidate_workspace import _git, _repository


@pytest.mark.parametrize("kind", ["agent", "workflow"])
@pytest.mark.parametrize("mode", ["completed", "cancelled", "capture-error"])
async def test_candidate_owns_adapter_worktree_release(tmp_path, monkeypatch, kind, mode):
    repo = _repository(tmp_path)
    source = LocalEnvironment(str(repo))
    entered, release, error_cancel_requested = asyncio.Event(), asyncio.Event(), asyncio.Event()
    leases, requests, cancellations = [], [], []
    old_worktrees = _git(repo, "worktree", "list", "--porcelain")
    artifacts = tmp_path / "artifacts"
    usage = tmp_path / "usage.jsonl"

    class CandidateWorkspace(EnvCandidateWorkspace):
        async def acquire(self, label):
            lease = await super().acquire(label)
            leases.append(lease)

            class ClosingLease:
                def __getattr__(self, name):
                    return getattr(lease, name)

                async def capture_changes(self):
                    if mode == "capture-error":
                        raise OSError("Inventory patch unavailable.")
                    return await lease.capture_changes()

                async def close_execution(self):
                    entered.set()
                    await release.wait()
                    await lease.close_execution()

                async def cleanup(self):
                    entered.set()
                    await release.wait()
                    await lease.cleanup()

            return ClosingLease()

    def respond(request):
        body = json.loads(request.content)
        requests.append(body["messages"][-1]["role"])
        response = completion_http_response(request, text="Recorded 42 units.")
        if len(requests) == 1:
            data = response.json()
            data["choices"][0]["finish_reason"] = "tool_calls"
            data["choices"][0]["message"].update(content=None, tool_calls=[tool_call(
                "inventory", "file_write",
                json.dumps({"path": "source.py", "mode": "create", "content": "value = 42\n", "overwrite": True}),
            )])
            return http_response(request, 200, json=data)
        return response

    install_sdk_transport(monkeypatch, "openai", respond)
    monkeypatch.setenv("OPENCOLLAB_API_USAGE_LOG", str(usage))
    monkeypatch.setenv("OPENCOLLAB_BUDGET_NUDGE_MODE", "off")
    monkeypatch.setenv("OPENCOLLAB_WRITE_NUDGE_MODE", "off")
    client = OpenCollab(
        repo, environment=source, model="inventory-fixture", provider="openai", api_key=__name__,
        base_url="https://fixture.invalid/v1",
        config={"wire_protocol": "chat_completions", "llm_stream_chat": False, "llm_max_retries": 0},
    )

    async def edit(child, _inputs):
        return await child.agent("Update the inventory.", tools=builtin_tools("file_write"))

    async def run_candidate(ctx):
        if kind == "agent":
            return await ctx.candidate_agent(
                "Update the inventory.", label="writer", tools=builtin_tools("file_write"),
            )
        return await ctx.candidate_workflow(edit, {}, label="writer")

    async def flow(ctx, _inputs):
        if mode == "capture-error":
            candidate_call = asyncio.create_task(run_candidate(ctx))
            try:
                await entered.wait()
                candidate_call.cancel("later inventory operator cancellation")
                error_cancel_requested.set()
                with pytest.raises(CandidateCaptureError) as captured:
                    await candidate_call
                assert str(captured.value.__cause__) == "Inventory patch unavailable."
                return "Inventory worktree retained."
            finally:
                await asyncio.gather(candidate_call, return_exceptions=True)
        candidate = await run_candidate(ctx)
        assert "+value = 42" in candidate.diff
        await ctx.adopt_candidate(candidate)
        return candidate.output

    async def run():
        try:
            return await client.workflow(
                flow, candidate_workspace=CandidateWorkspace(source), artifacts=artifacts, trace=False,
                budget=80_000, limit_mode="explicit", cleanup_timeout=2,
            )
        except asyncio.CancelledError as exc:
            cancellations.append(exc.args)
            raise

    operation = asyncio.create_task(run())
    try:
        await asyncio.wait_for(entered.wait(), 10)
        lease, = leases
        assert (Path(lease.candidate_workspace) / "source.py").read_text() == "value = 42\n"
        if mode == "cancelled":
            operation.cancel("inventory operator stopped")
            done, _ = await asyncio.wait({operation}, timeout=0.08)
            assert not done
        elif mode == "capture-error":
            await asyncio.wait_for(error_cancel_requested.wait(), 5)
        release.set()
        if mode == "cancelled":
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(asyncio.shield(operation), 10)
            assert cancellations == [("inventory operator stopped",)]
        else:
            result = await asyncio.wait_for(asyncio.shield(operation), 10)
            answer = "Inventory worktree retained." if mode == "capture-error" else "Recorded 42 units."
            assert (result.status, result.output, result.tokens) == ("completed", answer, 8)
        if mode == "capture-error":
            assert not lease.cleaned
            assert (Path(lease.candidate_workspace) / "source.py").read_text() == "value = 42\n"
        else:
            assert lease.cleaned and not Path(lease.candidate_workspace).exists()
            assert _git(repo, "worktree", "list", "--porcelain") == old_worktrees
        assert (repo / "source.py").read_text() == ("value = 42\n" if mode == "completed" else "value = 1\n")
        assert requests == ["user", "tool"]
        assert [json.loads(row)["usage"]["total_tokens"] for row in usage.read_text().splitlines()] == [4, 4]
        manifest = json.loads((artifacts / "workflow.json").read_text())
        assert manifest["tokens_spent"] == 8 and manifest["evidence_complete"]
        expected_state = ("stopped", "cancelled") if mode == "cancelled" else ("completed", None)
        assert (manifest["status"], manifest["reason"]) == expected_state
    finally:
        release.set()
        await asyncio.gather(operation, return_exceptions=True)
        for lease in leases:
            await lease.cleanup()
        await source.cleanup()


@pytest.mark.parametrize("cancel", [False, True])
@pytest.mark.parametrize("phase", ["pending_cleanup", "isolated_release"])
async def test_candidate_releases_outer_worktree_when_cancelled_during_cleanup(
    tmp_path, monkeypatch, cancel, phase,
):
    repository = _repository(tmp_path)
    entered, release = asyncio.Event(), asyncio.Event()
    candidates, isolated = [], []

    class Model:
        async def complete(self, messages, **kwargs):
            return LLMResponse(content="checked", usage=Usage(5, 10))

    class CandidateWorkspace(EnvCandidateWorkspace):
        async def acquire(self, label):
            lease = await super().acquire(label)
            candidates.append(lease)
            return lease

    async def edit(child, _inputs):
        (Path(child.workspace_root) / "report.txt").write_text("prepared report\n")
        assert await child.agent("review report", isolation="worktree", tools=[]) == "checked"
        environment = child.sessions[-1].env
        isolated.append(Path(environment.workspace))

        async def pause_cleanup():
            entered.set()
            await release.wait()

        if phase == "pending_cleanup":
            waits = 0
            wait = child.wait_for_pending_cleanup

            async def wait_for_cleanup():
                nonlocal waits
                waits += 1
                if waits == 2:
                    child._track_pending_cleanup(asyncio.create_task(pause_cleanup()))
                await wait()

            monkeypatch.setattr(child, "wait_for_pending_cleanup", wait_for_cleanup)
        else:
            cleanup = environment.cleanup

            async def finish():
                await pause_cleanup()
                await cleanup()

            monkeypatch.setattr(environment, "cleanup", finish)
        return "ready"

    async def flow(ctx, inputs):
        task = asyncio.create_task(ctx.candidate_workflow(edit, inputs, label="report", budget=10000))
        try:
            await asyncio.wait_for(entered.wait(), 5)
            assert "+prepared report" in (candidates[0].delivery_diff or "")
            assert Path(candidates[0].candidate_workspace, "report.txt").read_text() == "prepared report\n"
            assert isolated[0].is_dir()
            if cancel:
                task.cancel()
                await asyncio.sleep(0)
            release.set()
            if cancel:
                with pytest.raises(asyncio.CancelledError):
                    await task
                outcome = "cancelled"
            else:
                candidate = await task
                assert candidate.output == "ready"
                assert "+prepared report" in candidate.diff
                outcome = "finished"
            assert ctx.tokens_spent() == 15
            assert ctx.tokens_remaining() == 19985
            return outcome
        finally:
            release.set()
            await asyncio.gather(task, return_exceptions=True)

    environment = LocalEnvironment(str(repository))
    workspace = CandidateWorkspace(environment)
    try:
        result = await OpenCollab(repository, environment=environment, model="test-model").workflow(
            flow, llm=Model(), candidate_workspace=workspace, trace=False,
            limit_mode="explicit", budget=20000, timeout=10,
        )
        assert result.ok, result.reason
        assert result.output == ("cancelled" if cancel else "finished")
        assert result.tokens == 15
        candidate, = candidates
        assert not isolated[0].exists()
        worktree_list = _git(repository, "worktree", "list", "--porcelain")
        assert (
            Path(candidate.candidate_workspace).exists(),
            candidate.candidate_workspace in worktree_list,
            candidate.environment.revoked,
        ) == (False, False, True)
        assert candidate.cleaned
        assert _git(repository, "status", "--porcelain") == ""
    finally:
        for lease in reversed(candidates):
            await lease.cleanup()
        await environment.cleanup()


@pytest.mark.parametrize("slow", [False, True], ids=["settles-in-time", "still-saving"])
async def test_candidate_cancellation_retains_worktree_and_budget_during_pending_save(tmp_path, monkeypatch, slow):
    repo = _repository(tmp_path)
    started, release_save, receipt_saved = asyncio.Event(), asyncio.Event(), asyncio.Event()
    source = LocalEnvironment(str(repo))
    usage = tmp_path / "usage.jsonl"
    leases, requests = [], []

    class CandidateWorkspace(EnvCandidateWorkspace):
        async def acquire(self, label):
            lease = await super().acquire(label)
            leases.append(lease)
            return lease

    class Report(Tool):
        name = "write_inventory_receipt"
        description = "Finish assembling an inventory receipt."
        parameters = {"type": "object", "properties": {}}

        async def execute_with_runtime(self, params, runtime):
            async def publish():
                started.set()
                await release_save.wait()
                await runtime.environment.write_file("receipt.txt", "contents saved\n")
                receipt_saved.set()
                return "Receipt saved."

            return await await_owned_operation(publish(), propagate_cancellation=True)

    def respond(request):
        body = json.loads(request.content)
        requests.append(body["model"])
        response = completion_http_response(request, text="Inventory complete.").json()
        if body.get("tools") and not any(message["role"] == "tool" for message in body["messages"]):
            response["choices"][0].update(
                finish_reason="tool_calls", message={
                    "role": "assistant", "content": None, "tool_calls": [{
                        "id": "inventory-receipt", "type": "function", "function": {
                            "name": "write_inventory_receipt", "arguments": "{}",
                        },
                    }],
                },
            )
        return http_response(request, 200, json=response)

    install_sdk_transport(monkeypatch, "openai", respond)
    monkeypatch.setenv("OPENCOLLAB_API_USAGE_LOG", str(usage))
    monkeypatch.setenv("OPENCOLLAB_WRITE_NUDGE_MODE", "off")
    monkeypatch.setenv("OPENCOLLAB_BUDGET_NUDGE_MODE", "off")
    client = OpenCollab(
        repo, environment=source, model="inventory-fixture", provider="openai", api_key=tmp_path.name,
        base_url="https://fixture.invalid/v1",
        config={"wire_protocol": "chat_completions", "llm_stream_chat": False, "llm_max_retries": 0},
    )

    async def candidate(child, _inputs):
        result = await child.agent_run(
            "Save an inventory receipt.", tools=[Report()], budget=6_000,
            cleanup_timeout=0.25, run_control=RunControl(tool_cancellation_cleanup_timeout=6),
        )
        return result.output

    async def flow(ctx, _inputs):
        running = asyncio.create_task(ctx.candidate_workflow(candidate, {}, budget=10_000, label="inventory"))
        try:
            await asyncio.wait_for(started.wait(), 5)
            running.cancel("cancel only the first candidate")
            if not slow:
                release_save.set()
            done, _ = await asyncio.wait({running}, timeout=2)
            lease, = leases
            checkout = Path(lease.candidate_workspace)
            if slow:
                assert checkout.exists() and not receipt_saved.is_set()
                assert ctx.tokens_remaining() == 10_000
                assert ctx.pending_cleanup_tasks
            assert running in done
            with pytest.raises(asyncio.CancelledError):
                await running
        finally:
            release_save.set()
            await asyncio.gather(running, return_exceptions=True)
            await ctx.wait_for_pending_cleanup()
        assert receipt_saved.is_set()
        assert lease.cleaned and not checkout.exists()
        assert ctx.tokens_remaining() == 19_996
        return await ctx.agent("Confirm cancellation processing finished.", tools=[], budget=5_000)

    artifacts = tmp_path / "artifacts"
    initial = _git(repo, "worktree", "list", "--porcelain")
    try:
        result = await client.workflow(
            flow, artifacts=artifacts, trace=False, budget=20_000, limit_mode="explicit",
            candidate_workspace=CandidateWorkspace(source), cleanup_timeout=0.25, timeout=12,
        )
        assert (result.status, result.output, result.tokens) == ("completed", "Inventory complete.", 8)
        assert requests == ["inventory-fixture"] * 2
        assert [json.loads(line)["usage"]["total_tokens"] for line in usage.read_text().splitlines()] == [4, 4]
        manifest = json.loads((artifacts / "workflow.json").read_text())
        assert manifest["evidence_complete"] and manifest["tokens_spent"] == 8
        assert _git(repo, "worktree", "list", "--porcelain") == initial
        assert not (repo / "receipt.txt").exists()
    finally:
        release_save.set()
        for lease in leases:
            await lease.cleanup()
        await source.cleanup()


@pytest.mark.parametrize("stop", ["cancelled", "timeout"])
async def test_workflow_stop_ends_active_candidate_execution(tmp_path, monkeypatch, stop):
    repo = _repository(tmp_path)
    source = LocalEnvironment(str(repo))
    entered, stopped, reader_closed = asyncio.Event(), asyncio.Event(), asyncio.Event()
    leases, aborts, requests, cancellations = [], [], [], []
    artifacts = tmp_path / "artifacts"
    usage = tmp_path / "usage.jsonl"

    class CandidateWorkspace(EnvCandidateWorkspace):
        async def acquire(self, label):
            lease = await super().acquire(label)
            leases.append(lease)
            environment = lease.environment
            abort = environment.abort

            async def stop_reader():
                aborts.append(environment.workspace)
                stopped.set()
                await abort()

            environment.abort = stop_reader
            return lease

    class Reader(Tool):
        name = "read_inventory_transaction"
        description = "Read inventory while the workspace owns the open transaction."
        parameters = {"type": "object", "properties": {}}

        async def execute_with_runtime(self, params, runtime):
            entered.set()
            while not stopped.is_set():
                try:
                    await stopped.wait()
                except asyncio.CancelledError:
                    continue
            reader_closed.set()
            return "Inventory transaction closed."

    def respond(request):
        requests.append(request.url.path)
        response = completion_http_response(request, text="Inventory read.").json()
        response["choices"][0].update(
            finish_reason="tool_calls", message={
                "role": "assistant", "content": None, "tool_calls": [{
                    "id": "read-inventory", "type": "function", "function": {
                        "name": "read_inventory_transaction", "arguments": "{}",
                    },
                }],
            },
        )
        return http_response(request, 200, json=response)

    install_sdk_transport(monkeypatch, "openai", respond)
    monkeypatch.setenv("OPENCOLLAB_API_USAGE_LOG", str(usage))
    monkeypatch.setenv("OPENCOLLAB_WRITE_NUDGE_MODE", "off")
    monkeypatch.setenv("OPENCOLLAB_BUDGET_NUDGE_MODE", "off")
    client = OpenCollab(
        repo, environment=source, model="inventory-fixture", provider="openai", api_key=tmp_path.name,
        base_url="https://fixture.invalid/v1",
        config={"wire_protocol": "chat_completions", "llm_stream_chat": False, "llm_max_retries": 0},
    )

    async def candidate(child, _inputs):
        result = await child.agent_run(
            "Read inventory.", tools=[Reader()], budget=6_000,
            cleanup_timeout=0.25, run_control=RunControl(tool_cancellation_cleanup_timeout=5),
        )
        return result.output

    async def flow(ctx, _inputs):
        return await ctx.candidate_workflow(candidate, {}, budget=10_000, label="inventory")

    async def run():
        try:
            return await client.workflow(
                flow, artifacts=artifacts, trace=False, budget=20_000, limit_mode="explicit",
                candidate_workspace=CandidateWorkspace(source), cleanup_timeout=0.75,
                timeout=6 if stop == "timeout" else 12,
            )
        except asyncio.CancelledError as exc:
            cancellations.append(exc.args)
            raise

    initial = _git(repo, "worktree", "list", "--porcelain")
    operation = asyncio.create_task(run())
    try:
        await asyncio.wait_for(entered.wait(), 5)
        if stop == "cancelled":
            operation.cancel("stop inventory workflow")
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(asyncio.shield(operation), 10)
            assert cancellations == [("stop inventory workflow",)]
        else:
            result = await asyncio.wait_for(asyncio.shield(operation), 10)
            assert (result.status, result.reason, result.tokens) == ("stopped", "timeout", 4)
            assert result.metrics["session_quiesced"] is True
        lease, = leases
        assert aborts == [lease.environment.workspace] and reader_closed.is_set()
        assert lease.cleaned and not Path(lease.candidate_workspace).exists()
        assert not source.revoked and await source.read_file("source.py") == "value = 1\n"
        assert _git(repo, "worktree", "list", "--porcelain") == initial
        assert requests == ["/v1/chat/completions"]
        assert [json.loads(line)["usage"]["total_tokens"] for line in usage.read_text().splitlines()] == [4]
        manifest = json.loads((artifacts / "workflow.json").read_text())
        assert (manifest["status"], manifest["reason"]) == ("stopped", stop)
        assert manifest["evidence_complete"] and manifest["tokens_spent"] == 4
    finally:
        stopped.set()
        if not operation.done():
            operation.cancel()
        await asyncio.gather(operation, return_exceptions=True)
        for lease in leases:
            await lease.cleanup()
        await source.cleanup()
