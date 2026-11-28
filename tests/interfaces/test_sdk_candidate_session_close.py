from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest

from opencollab import OpenCollab, RunError
from opencollab.bootstrap import container
from opencollab.tools import builtin_tools
from tests.interfaces.test_sdk_candidate_runtime_artifacts import EditingModel
from tests.workflows.test_workflow_candidate_workspace import _git, _repository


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

            async def await_worktree_release():
                while checkout.exists():
                    await asyncio.sleep(0.01)

            await asyncio.wait_for(await_worktree_release(), 5)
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
