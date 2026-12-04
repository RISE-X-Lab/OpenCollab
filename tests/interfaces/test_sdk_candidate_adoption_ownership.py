from __future__ import annotations

import asyncio
import json
import shlex
import subprocess
import sys

import pytest

from opencollab.adapters.candidate_workspace import EnvCandidateWorkspace
from opencollab.adapters.env import LocalEnvironment
from opencollab.sdk import OpenCollab
from opencollab.tools import builtin_tools
from tests.support.provider_sdk_http import completion_http_response, http_response, install_sdk_transport
from tests.support.worktree_delivery_support import git


@pytest.mark.parametrize("join", [False, True], ids=["plain-gather", "explicit-join"])
@pytest.mark.parametrize("paused_phase", ["revision", "publication"])
async def test_sdk_failure_waits_for_in_flight_candidate_publication(tmp_path, join, paused_phase):
    workspace = tmp_path / "repo"
    workspace.mkdir()
    source = workspace / "app.py"
    original = "def subtotal(price, count):\n    return 0\n"
    proposed = "def subtotal(price, count):\n    return price * count\n"
    source.write_text(original)
    (workspace / "test_app.py").write_text(
        "from app import subtotal\n\n"
        "def test_invoice():\n"
        "    assert subtotal(5, 4) == 20\n"
    )
    for args in (
        ("init", "-q"), ("add", "app.py", "test_app.py"),
        ("-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
         "-c", "commit.gpgsign=false", "commit", "-qm", "Prepare invoice fixture"),
    ):
        subprocess.run(["git", *args], cwd=workspace, check=True, capture_output=True)
    starting, publishing, failed = asyncio.Event(), asyncio.Event(), asyncio.Event()
    sibling_failure = ValueError("Optional notes are unavailable")
    owner = LocalEnvironment(str(workspace))
    adoption_tasks = []
    verified = []
    candidate_ready = False

    class SlowPublication(EnvCandidateWorkspace):
        async def pause(self):
            starting.set()
            await publishing.wait()

        async def source_revision(self):
            if candidate_ready and paused_phase == "revision" and not starting.is_set():
                await self.pause()
            return await super().source_revision()

        async def adopt_run(self, candidate, preserve_paths=()):
            if paused_phase == "publication":
                await self.pause()
            await super().adopt_run(candidate, preserve_paths)

    async def candidate_work(child, _args):
        write, bash = builtin_tools("file_write", "bash", headless=False)
        await child.execute_verification(write, {"path": "app.py", "mode": "create", "content": proposed})
        output = await child.execute_verification(bash, {
            "command": f"{shlex.quote(sys.executable)} -B -m pytest -q -rA -p no:cacheprovider test_app.py",
        })
        assert "1 passed" in output and "test_app.py::test_invoice" in output
        verified.append(output)
        return "candidate ready"

    async def workflow(ctx, inputs):
        nonlocal candidate_ready
        candidate = await ctx.candidate_workflow(candidate_work, inputs, label="invoice", budget=4000)
        assert candidate.output == "candidate ready"
        assert "+    return price * count" in candidate.diff
        candidate_ready = True

        async def check_notes():
            await starting.wait()
            failed.set()
            raise sibling_failure

        adopting = asyncio.create_task(ctx.adopt_candidate(candidate))
        adoption_tasks.append(adopting)
        if join:
            _published, error = await asyncio.gather(adopting, check_notes(), return_exceptions=True)
            raise error
        await asyncio.gather(adopting, check_notes())

    artifacts = tmp_path / "artifacts"
    client = OpenCollab(workspace, model="offline", environment=owner)
    job = asyncio.create_task(client.workflow(
        workflow, budget=10_000, limit_mode="explicit", timeout=15, cleanup_timeout=2,
        trace=False, artifacts=artifacts, candidate_workspace=SlowPublication(owner),
    ))
    try:
        await asyncio.wait_for(failed.wait(), 10)
        await asyncio.wait({job}, timeout=0.2)
        assert not job.done()
        assert not (artifacts / "workflow.json").exists()
        assert source.read_text() == original
        publishing.set()
        result = await asyncio.wait_for(job, 10)
        assert adoption_tasks[0].done()
        assert adoption_tasks[0].result() is None
        assert result.status == "failed" and result.error is sibling_failure
        assert len(verified) == 1 and source.read_text() == proposed
        manifest = json.loads((artifacts / "workflow.json").read_text())
        assert manifest["status"] == "failed" and manifest["evidence_complete"] is True
        assert not owner.revoked
    finally:
        publishing.set()
        await asyncio.gather(job, *adoption_tasks, return_exceptions=True)
        await owner.cleanup()


@pytest.mark.parametrize("entry", ["agent", "workflow"])
async def test_sdk_adoption_releases_ownership_at_the_call_boundary(tmp_path, monkeypatch, entry):
    workspace = tmp_path / "invoice"
    workspace.mkdir()
    source = workspace / "app.py"
    source.write_text("def subtotal(price, count):\n    return 0\n")
    proposed = "def subtotal(price, count):\n    return price * count\n"

    git(workspace, "init", "-q")
    git(workspace, "add", "app.py")
    git(workspace, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
        "-c", "commit.gpgsign=false", "commit", "-qm", "Prepare invoice")
    original_index = (workspace / ".git" / "index").read_bytes()
    original_worktrees = git(workspace, "worktree", "list", "--porcelain")
    native_applied, release_receipt = asyncio.Event(), asyncio.Event()
    published, release_worker = asyncio.Event(), asyncio.Event()
    failed = asyncio.Event()
    workers, requests = [], []
    artifacts = tmp_path / "records"

    class LocalGitWithDelayedReceipt(LocalEnvironment):
        async def exec_cmd(self, command, *args, **kwargs):
            result = await super().exec_cmd(command, *args, **kwargs)
            if (
                " apply --binary --whitespace=nowarn " in command
                and ".candidate-adopt-" in command and not native_applied.is_set()
            ):
                assert source.read_text() == proposed
                native_applied.set()
                await release_receipt.wait()
            return result

    async def respond(request):
        messages = json.loads(request.content)["messages"]
        if any(message["role"] == "tool" for message in messages):
            requests.append("report")
            return completion_http_response(request, text="Invoice formula ready.", output_tokens=5)
        requests.append("write")
        payload = completion_http_response(request).json()
        payload["choices"][0]["finish_reason"] = "tool_calls"
        payload["choices"][0]["message"].update(content=None, tool_calls=[{
            "id": "edit-invoice", "type": "function", "function": {
                "name": "file_write", "arguments": json.dumps({
                    "path": "app.py", "mode": "create", "content": proposed,
                }),
            },
        }])
        return http_response(request, 200, json=payload)

    install_sdk_transport(monkeypatch, "openai", respond)
    monkeypatch.setenv("OPENCOLLAB_API_USAGE_LOG", str(tmp_path / "usage.jsonl"))
    monkeypatch.setenv("OPENCOLLAB_BUDGET_NUDGE_MODE", "off")
    monkeypatch.setenv("OPENCOLLAB_WRITE_NUDGE_MODE", "off")
    environment = LocalGitWithDelayedReceipt(str(workspace))
    app = OpenCollab(
        workspace, environment=environment, provider="openai", model="gpt-4o", api_key=tmp_path.name,
        base_url="https://fixture.invalid/v1",
        config={"wire_protocol": "chat_completions", "llm_stream_chat": False, "llm_max_retries": 0},
    )
    optional_error = ValueError("The optional invoice notes are unavailable")

    async def edit(candidate_ctx, _inputs):
        return await candidate_ctx.agent(
            "Repair the invoice.", label="edit", tools=builtin_tools("file_write"),
        )

    async def flow(ctx, inputs):
        if entry == "agent":
            candidate = await ctx.candidate_agent(
                "Repair the invoice.", label="invoice", tools=builtin_tools("file_write"),
            )
        else:
            candidate = await ctx.candidate_workflow(edit, inputs, label="invoice")
        assert candidate.output == "Invoice formula ready."
        assert "+    return price * count" in candidate.diff

        async def publish_and_acknowledge():
            await ctx.adopt_candidate(candidate)
            published.set()
            await release_worker.wait()

        async def load_optional_notes():
            await native_applied.wait()
            failed.set()
            raise optional_error

        worker = asyncio.create_task(publish_and_acknowledge())
        workers.append(worker)
        await asyncio.gather(worker, load_optional_notes())

    job = asyncio.create_task(app.workflow(
        flow, limit_mode="explicit", budget=10_000, timeout=40, cleanup_timeout=10,
        trace=False, artifacts=artifacts,
    ))
    try:
        await asyncio.wait_for(failed.wait(), 20)
        done, _ = await asyncio.wait({job}, timeout=0.2)
        assert not done
        assert not (artifacts / "workflow.json").exists()
        release_receipt.set()
        await asyncio.wait_for(published.wait(), 10)
        result = await asyncio.wait_for(asyncio.shield(job), 2)
        manifest = json.loads((artifacts / "workflow.json").read_text())
        assert result.error is optional_error
        assert result.status == manifest["status"] == "failed"
        assert result.tokens == manifest["tokens_spent"] == 11
        assert manifest["evidence_complete"] is True
        assert not workers[0].done()
        assert requests == ["write", "report"]
        assert (workspace / ".git" / "index").read_bytes() == original_index
        assert git(workspace, "worktree", "list", "--porcelain") == original_worktrees
        assert source.read_text() == proposed
        test = "from app import subtotal\nassert subtotal(7, 6) == 42"
        subprocess.run([sys.executable, "-B", "-c", test], cwd=workspace, check=True)
    finally:
        release_receipt.set()
        release_worker.set()
        await asyncio.gather(job, *workers, return_exceptions=True)
        await environment.cleanup()
