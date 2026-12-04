from __future__ import annotations

import asyncio
import json
import threading
from pathlib import Path

import pytest

from opencollab import OpenCollab, RunError
from opencollab.bootstrap import container
from opencollab.tools import builtin_tools
from tests.interfaces.test_sdk_candidate_runtime_artifacts import EditingModel
from tests.support.provider_sdk_http import completion_http_response, install_sdk_transport
from tests.workflows.test_workflow_candidate_workspace import _git, _repository


async def _wait_for_worktree_release(checkout):
    async def released():
        while checkout.exists():
            await asyncio.sleep(0.01)

    await asyncio.wait_for(released(), 5)


async def test_candidate_workflow_returns_unused_budget_while_runtime_closes(tmp_path, monkeypatch):
    repo = _repository(tmp_path)
    worktrees = _git(repo, "worktree", "list", "--porcelain")
    artifacts = tmp_path / "artifacts"
    usage_log = tmp_path / "usage.jsonl"
    monkeypatch.setenv("OPENCOLLAB_API_USAGE_LOG", str(usage_log))
    monkeypatch.setenv("OPENCOLLAB_BUDGET_NUDGE_MODE", "off")
    monkeypatch.setenv("OPENCOLLAB_WRITE_NUDGE_MODE", "off")
    close_started, release_close = asyncio.Event(), asyncio.Event()
    requests, closed, checkouts = [], [], []

    def respond(request):
        prompt = json.loads(request.content)["messages"][-1]["content"]
        requests.append(prompt)
        return completion_http_response(request, text=prompt, output_tokens=5)

    install_sdk_transport(monkeypatch, "openai", respond)

    async def count_inventory(child, _inputs):
        answer = await child.agent("Inventory counted.", tools=[], budget=10_000)
        session, = child.sessions
        checkouts.append(Path(session.env.workspace))

        async def close_inventory():
            close_started.set()
            await release_close.wait()
            closed.append(await session.env.read_file("source.py"))

        session.own_runtime(close_inventory)
        return answer

    async def flow(ctx, inputs):
        try:
            candidate = await ctx.candidate_workflow(count_inventory, inputs, label="inventory", budget=30_000)
            assert candidate.output == "Inventory counted."
            assert close_started.is_set()
            balance = ctx.tokens_remaining()
            answer = await ctx.agent("Inventory published.", label="publish", tools=[], budget=10_000)
            assert checkouts[0].is_dir() and not closed
            return {"balance": balance, "answer": answer}
        finally:
            release_close.set()

    result = await OpenCollab(
        repo, model="gpt-4o", provider="openai", api_key=tmp_path.name,
        base_url="https://fixture.invalid/v1",
        config={"wire_protocol": "chat_completions", "llm_stream_chat": False, "llm_max_retries": 0},
    ).workflow(flow, artifacts=artifacts, budget=30_000, timeout=15, cleanup_timeout=0.25,
               trace=False, limit_mode="explicit")

    assert result.ok and result.output == {"balance": 29_993, "answer": "Inventory published."}
    assert result.metrics["execution_quiesced"] is True
    assert requests == ["Inventory counted.", "Inventory published."]
    assert closed == ["value = 1\n"]
    checkout, = checkouts
    assert not checkout.exists()
    assert _git(repo, "worktree", "list", "--porcelain") == worktrees
    manifest = json.loads((artifacts / "workflow.json").read_text())
    assert manifest["evidence_complete"] is True
    assert result.tokens == manifest["tokens_spent"] == 14
    usage = [json.loads(line)["usage"]["total_tokens"] for line in usage_log.read_text().splitlines()]
    assert usage == [7, 7]


@pytest.mark.parametrize("close_outcome", ["complete", "failure", "deadline"])
async def test_candidate_workflow_closes_sessions_before_releasing_their_checkout(
    tmp_path, monkeypatch, close_outcome,
):
    repo = _repository(tmp_path)
    source = repo / "source.py"
    worktrees = _git(repo, "worktree", "list", "--porcelain")
    close_started, release_close = asyncio.Event(), asyncio.Event()
    sessions, models, closed, candidates = [], [], [], []
    artifacts = tmp_path / "artifacts"
    receipt = tmp_path / "close-receipt.txt"

    class Model(EditingModel):
        def __init__(self, **_kwargs):
            super().__init__()
            models.append(self)

        def context_window(self):
            return 100_000

        async def close(self):
            session, = sessions
            closed.append(await session.env.read_file("source.py"))
            if close_outcome == "failure":
                raise OSError("provider close failed")

    monkeypatch.setattr(container, "LLMClient", Model)
    monkeypatch.setenv("OPENCOLLAB_API_USAGE_LOG", str(tmp_path / "usage.jsonl"))

    async def edit(child, _inputs):
        output = await child.agent("edit source.py", tools=builtin_tools("file_write"))
        session, = child.sessions
        sessions.append(session)

        async def write_receipt():
            close_started.set()
            await release_close.wait()
            with receipt.open("a", encoding="utf-8") as stream:
                stream.write(await session.env.read_file("source.py"))

        session.own_runtime(write_receipt)
        return output

    async def flow(ctx, inputs):
        candidate = await ctx.candidate_workflow(edit, inputs, label="edit")
        candidates.append(candidate)
        await ctx.adopt_candidate(candidate)
        return candidate.output

    running = asyncio.create_task(OpenCollab(
        repo, model="gpt-4o", provider="openai", api_key=tmp_path.name,
    ).workflow(
        flow, artifacts=artifacts, trace=False, limit_mode="explicit", budget=10_000,
        cleanup_timeout=0.15 if close_outcome == "deadline" else 5,
    ))
    checkout = None
    try:
        await asyncio.wait_for(close_started.wait(), 5)
        session, = sessions
        checkout = Path(session.env.workspace)
        assert checkout != repo
        assert (checkout / "source.py").read_text() == "value = 2\n"
        assert source.read_text() == "value = 1\n"
        assert not running.done()
        if close_outcome != "deadline":
            release_close.set()

        if close_outcome != "complete":
            with pytest.raises(RunError):
                await asyncio.wait_for(asyncio.shield(running), 5)
        else:
            result = await asyncio.wait_for(running, 5)
            assert result.ok and result.output == "done"
            assert result.metrics["sessions"] == 1
            assert result.metrics["execution_quiesced"] is True
            manifest = json.loads((artifacts / "workflow.json").read_text())
            assert result.tokens == manifest["tokens_spent"] == 12
            assert manifest["evidence_complete"] is True
        candidate, = candidates
        assert "+value = 2" in candidate.diff
        if close_outcome == "complete":
            assert not candidate.lifecycle_errors
        elif close_outcome == "failure":
            assert "provider close failed" in candidate.lifecycle_errors[0]
        else:
            assert "candidate workflow cleanup exceeded its deadline" in candidate.lifecycle_errors[0]
            assert not receipt.exists()
            assert await session.env.read_file("source.py") == "value = 2\n"
            release_close.set()

            await _wait_for_worktree_release(checkout)
        assert receipt.read_text() == "value = 2\n"
        assert closed == ["value = 2\n"]
        assert models[0].calls == 2
        assert source.read_text() == "value = 2\n"
        assert _git(repo, "worktree", "list", "--porcelain") == worktrees
    finally:
        release_close.set()
        if not running.done():
            running.cancel()
        await asyncio.gather(running, return_exceptions=True)


async def test_candidate_workflow_accepts_close_that_finishes_after_adoption(tmp_path, monkeypatch):
    repo = _repository(tmp_path)
    adopted = asyncio.Event()
    closed = []
    worktrees = _git(repo, "worktree", "list", "--porcelain")

    class Model(EditingModel):
        def __init__(self, **_kwargs):
            super().__init__()

        def context_window(self):
            return 100_000

        async def close(self):
            await asyncio.wait_for(adopted.wait(), 3)
            closed.append(True)

    monkeypatch.setattr(container, "LLMClient", Model)
    monkeypatch.setenv("OPENCOLLAB_API_USAGE_LOG", str(tmp_path / "usage.jsonl"))

    async def edit(child, _inputs):
        return await child.agent("edit source.py", tools=builtin_tools("file_write"))

    async def flow(ctx, inputs):
        candidate = await ctx.candidate_workflow(edit, inputs, label="edit")
        await ctx.adopt_candidate(candidate)
        adopted.set()
        return candidate.output

    result = await OpenCollab(
        repo, model="gpt-4o", provider="openai", api_key=tmp_path.name,
    ).workflow(flow, trace=False, limit_mode="explicit", budget=10_000, cleanup_timeout=0.5)
    assert result.ok and result.output == "done"
    assert result.metrics["execution_quiesced"] is True
    assert (repo / "source.py").read_text() == "value = 2\n"
    assert closed == [True]
    assert _git(repo, "worktree", "list", "--porcelain") == worktrees


async def test_candidate_workflow_cleanup_deadline_includes_close_side_autosave(tmp_path, monkeypatch):
    repo = _repository(tmp_path)
    writing, close_returned = asyncio.Event(), asyncio.Event()
    release_save = threading.Event()
    loop = asyncio.get_running_loop()
    sessions = []
    contexts = []

    async def edit(child, _inputs):
        output = await child.agent("edit source.py", tools=builtin_tools("file_write"))
        session, = child.sessions
        sessions.append(session)
        await child.wait_for_pending_cleanup()
        append = session.store.append_snapshot_delta

        def hold_save(path, **kwargs):
            loop.call_soon_threadsafe(writing.set)
            if not release_save.wait(5):
                raise TimeoutError("test did not release the journal writer")
            return append(path, **kwargs)

        monkeypatch.setattr(session.store, "append_snapshot_delta", hold_save)

        async def save_on_close():
            assert session.enqueue_auto_save() is not None
            await asyncio.wait_for(writing.wait(), 2)
            close_returned.set()

        session.own_runtime(save_on_close)
        return output

    async def flow(ctx, inputs):
        contexts.append(ctx)
        candidate = await ctx.candidate_workflow(edit, inputs, label="edit")
        assert "+value = 2" in candidate.diff
        await ctx.adopt_candidate(candidate)
        return candidate.output

    running = asyncio.create_task(OpenCollab(repo, model="controlled").workflow(
        flow, llm=EditingModel(), trace=False, limit_mode="explicit", budget=10_000,
        artifacts=tmp_path / "artifacts", cleanup_timeout=0.15,
    ))
    try:
        await asyncio.wait_for(close_returned.wait(), 5)
        session, = sessions
        checkout = Path(session.env.workspace)
        with pytest.raises(RunError, match="without finalized execution evidence"):
            await asyncio.wait_for(asyncio.shield(running), 2)
        context, = contexts
        assert context.pending_cleanup_tasks
        assert session.pending_cleanup_tasks
        assert await session.env.read_file("source.py") == "value = 2\n"
        assert (repo / "source.py").read_text() == "value = 2\n"
    finally:
        release_save.set()
        await asyncio.gather(running, return_exceptions=True)

    await _wait_for_worktree_release(checkout)
