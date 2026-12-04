from __future__ import annotations

import asyncio
import json
from pathlib import Path

import openai
import pytest

from opencollab import OpenCollab, RunError
from opencollab.adapters.candidate_workspace import EnvCandidateWorkspace
from opencollab.adapters.env import LocalEnvironment
from tests.interfaces.test_sdk_candidate_session_close import _wait_for_worktree_release
from tests.support.provider_sdk_http import completion_http_response, provider_http
from tests.workflows.test_workflow_candidate_workspace import _git, _repository


@pytest.mark.parametrize("close_outcome", ["complete", "failure", "deadline"])
async def test_candidate_agent_closes_native_transport_before_releasing_checkout(
    tmp_path, monkeypatch, close_outcome,
):
    repo = _repository(tmp_path)
    worktrees = _git(repo, "worktree", "list", "--porcelain")
    close_started, release_close = asyncio.Event(), asyncio.Event()
    requests, close_reads, candidates, contexts = [], [], [], []
    clients, rollover = [], []
    artifacts = tmp_path / "artifacts"
    usage_log = tmp_path / "usage.jsonl"
    monkeypatch.setenv("OPENCOLLAB_API_USAGE_LOG", str(usage_log))

    class CandidateWorkspace(EnvCandidateWorkspace):
        async def acquire(self, label):
            self.lease = await super().acquire(label)
            return self.lease

    workspace = CandidateWorkspace(LocalEnvironment(str(repo)))
    http = provider_http("openai")
    sdk_type = openai.AsyncOpenAI

    def respond(request):
        requests.append(request)
        return completion_http_response(request, text="Inventory recorded.", output_tokens=5)

    class AuditingClient(http.AsyncClient):
        async def aclose(self):
            close_started.set()
            try:
                await release_close.wait()
                close_reads.append(await workspace.lease.environment.read_file("source.py"))
                if close_outcome == "failure":
                    raise OSError("inventory transport close failed")
            finally:
                await super().aclose()

    def create_sdk(**kwargs):
        client_type = AuditingClient if not clients else http.AsyncClient
        client = client_type(transport=http.MockTransport(respond))
        clients.append(client)
        return sdk_type(**kwargs, http_client=client)

    monkeypatch.setattr(openai, "AsyncOpenAI", create_sdk)

    async def flow(ctx, _args):
        contexts.append(ctx)
        candidate = await ctx.candidate_agent("Report inventory.", label="inventory", tools=[], budget=10_000)
        candidates.append(candidate)
        if close_outcome == "deadline":
            rollover.append(ctx.tokens_remaining())
            rollover.append(await ctx.agent("Check inventory again.", tools=[], budget=29_993))
        return candidate.output

    running = asyncio.create_task(OpenCollab(
        repo, model="gpt-4o", provider="openai", api_key=tmp_path.name,
        base_url="https://fixture.invalid/v1",
        config={"wire_protocol": "chat_completions", "llm_stream_chat": False, "llm_max_retries": 0},
    ).workflow(
        flow, candidate_workspace=workspace, artifacts=artifacts, trace=False,
        budget=30_000, limit_mode="explicit", cleanup_timeout=0.2 if close_outcome == "deadline" else 5,
    ))
    try:
        await asyncio.wait_for(close_started.wait(), 5)
        checkout = Path(workspace.lease.candidate_workspace)
        assert checkout.is_dir()
        assert await workspace.lease.environment.read_file("source.py") == "value = 1\n"

        if close_outcome != "deadline":
            assert not candidates
            release_close.set()
        if close_outcome == "complete":
            result = await asyncio.wait_for(running, 5)
            assert result.ok and result.output == "Inventory recorded."
            manifest = json.loads((artifacts / "workflow.json").read_text())
            assert manifest["evidence_complete"] is True
            assert result.tokens == manifest["tokens_spent"] == 7
        else:
            with pytest.raises(RunError, match="without finalized execution evidence") as caught:
                await asyncio.wait_for(asyncio.shield(running), 5)
            assert not (artifacts / "workflow.json").exists()
            candidate, = candidates
            if close_outcome == "failure":
                assert "inventory transport close failed" in candidate.lifecycle_errors[0]
                error = caught.value
                errors = []
                while error is not None:
                    errors.append(str(error))
                    error = error.__cause__
                assert any("inventory transport close failed" in message for message in errors)
            else:
                assert "candidate agent cleanup exceeded its deadline" in candidate.lifecycle_errors[0]
                assert await workspace.lease.environment.read_file("source.py") == "value = 1\n"
                assert rollover == [29_993, "Inventory recorded."]
                release_close.set()
        await _wait_for_worktree_release(checkout)
        expected_calls = 2 if close_outcome == "deadline" else 1
        assert len(requests) == expected_calls and close_reads == ["value = 1\n"]
        assert contexts[0].tokens_remaining() == 30_000 - 7 * expected_calls
        records = [json.loads(line) for line in usage_log.read_text().splitlines()]
        assert sum((row.get("usage") or {}).get("total_tokens", 0) for row in records) == 7 * expected_calls
        assert _git(repo, "worktree", "list", "--porcelain") == worktrees
    finally:
        release_close.set()
        if not running.done():
            running.cancel()
        await asyncio.gather(running, return_exceptions=True)
