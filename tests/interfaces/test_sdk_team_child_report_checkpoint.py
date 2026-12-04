"""Deliver an accepted child report when its terminal checkpoint fails."""

from __future__ import annotations

import errno
import json

import pytest

from opencollab import OpenCollab
from opencollab.application.scheduler import Scheduler
from opencollab.application.session import Session
from opencollab.domain.pending import RowStatus
from tests.support.provider_sdk_http import completion_http_response, http_response, install_sdk_transport


def _tool_response(request, call_id, name, arguments, *, content=None):
    payload = completion_http_response(request).json()
    choice, = payload["choices"]
    choice["finish_reason"] = "tool_calls"
    choice["message"].update(content=content, tool_calls=[{
        "id": call_id, "type": "function",
        "function": {"name": name, "arguments": json.dumps(arguments)},
    }])
    return http_response(request, 200, json=payload)


@pytest.mark.parametrize("review", [
    "healthy", "checkpoint-failure", "provider-failure", "provider-failure-after-tool", "filtered-checkpoint",
    "truncated", "truncated-checkpoint", "reasoning-checkpoint",
])
async def test_team_retains_accepted_child_report_with_checkpoint_error(tmp_path, monkeypatch, review):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "inventory.txt").write_text("Count by record.\n")
    artifacts = tmp_path / "artifacts"
    usage = tmp_path / "usage.jsonl"
    team = tmp_path / "team.yaml"
    team.write_text(
        "entry: lead\nroles:\n"
        "  lead:\n    model: lead-test\n    prompt: Coordinate inventory review.\n"
        "    tools: [spawn_agent, file_write]\n"
        "  reviewer:\n    model: reviewer-test\n    prompt: Review inventory.\n    tools: [file_read]\n"
        "topology:\n  lead: [reviewer]\n  reviewer: []\n"
    )
    report = "Reviewed inventory count 42."
    decision = workspace / "decision.txt"
    calls, delivered, parent_receipts, failed_checkpoints = [], [], [], []
    checkpoint_error = OSError(errno.ENOSPC, "reviewer checkpoint is out of space")
    failed_phase = {
        "checkpoint-failure": "done", "filtered-checkpoint": "stopped",
        "truncated-checkpoint": "stopped", "reasoning-checkpoint": "stopped",
    }.get(review)
    truncated = review in {"truncated", "truncated-checkpoint", "reasoning-checkpoint"}
    expect_report = review in {"healthy", "checkpoint-failure", "truncated", "truncated-checkpoint"}
    save = Session.save
    wake = Scheduler._wake

    def snapshot(session, path):
        if session.agent.name == "reviewer" and session.phase.value == failed_phase and not failed_checkpoints:
            failed_checkpoints.append(path)
            raise checkpoint_error
        return save(session, path)

    async def observe_delivery(scheduler, parent_aid, call_id, result, status, **kwargs):
        if call_id == "review-1":
            delivered.append((status, result, kwargs.get("error")))
        return await wake(scheduler, parent_aid, call_id, result, status, **kwargs)

    def respond(request):
        body = json.loads(request.content)
        model = body["model"]
        calls.append(model)
        if model == "reviewer-test":
            if review == "provider-failure-after-tool" and calls.count(model) == 1:
                return _tool_response(request, "inventory", "file_read", {"path": "inventory.txt"}, content=report)
            if review in {"provider-failure", "provider-failure-after-tool"}:
                return http_response(request, 503, json={
                    "error": {"type": "service_unavailable", "message": "review could not start"},
                })
            response = completion_http_response(request, text=report)
            if review == "filtered-checkpoint" or truncated:
                payload = response.json()
                choice, = payload["choices"]
                choice["finish_reason"] = "length" if truncated else "content_filter"
                if review == "reasoning-checkpoint":
                    choice["message"].update(content=None, reasoning_content=report)
                return http_response(request, 200, json=payload)
            return response
        results = {row["tool_call_id"]: row["content"] for row in body["messages"] if row["role"] == "tool"}
        if "review-1" not in results:
            return _tool_response(request, "review-1", "spawn_agent", {"role": "reviewer", "task": "Check the count."})
        if "decision-1" not in results:
            parent_receipts.append(results["review-1"])
            value = "review count 42" if report in parent_receipts[-1] else "review not available"
            return _tool_response(request, "decision-1", "file_write", {
                "mode": "create", "path": decision.name, "content": value + "\n",
            })
        return completion_http_response(request, text=decision.read_text().strip())

    monkeypatch.setattr(Session, "save", snapshot)
    monkeypatch.setattr(Scheduler, "_wake", observe_delivery)
    monkeypatch.setenv("OPENCOLLAB_API_USAGE_LOG", str(usage))
    monkeypatch.setenv("OPENCOLLAB_BUDGET_NUDGE_MODE", "off")
    monkeypatch.setenv("OPENCOLLAB_WRITE_NUDGE_MODE", "off")
    install_sdk_transport(monkeypatch, "openai", respond)
    client = OpenCollab(
        workspace, provider="openai", model="lead-test", api_key=tmp_path.name, base_url="https://fixture.invalid/v1",
        config={"wire_protocol": "chat_completions", "llm_stream_chat": False, "llm_max_retries": 0},
    )
    result = await client.team(
        "Review and record inventory.", config=team, artifacts=artifacts, use_worktrees=False,
        trace=False, timeout=8, cleanup_timeout=2, budget=20_000,
    )
    assert calls == ["lead-test", "reviewer-test", *(
        ["reviewer-test"] if review == "provider-failure-after-tool" else []
    ), "lead-test", "lead-test"]
    actual_usage = [json.loads(line) for line in usage.read_text().splitlines()]
    assert result.tokens == sum((row.get("usage") or {}).get("total_tokens", 0) for row in actual_usage)
    assert result.tokens == (12 if review == "provider-failure" else 16)
    (status, message, error), = delivered
    assert parent_receipts == [message]
    if failed_phase is None:
        assert result.status == "completed" and not failed_checkpoints
    if review == "healthy":
        assert status is RowStatus.DONE and error is None
        assert message == report
    else:
        assert status is RowStatus.FAILED
        if failed_phase is not None:
            assert len(failed_checkpoints) == 1
            assert error == f"Error: OSError: {checkpoint_error}"
            assert result.status == "failed" and "session persistence failed" in result.reason
        elif review == "truncated":
            assert error == "Error: agent stopped: output truncated: provider reached its generation limit"
        else:
            assert "503" in error
        if expect_report:
            assert message == f"{error}\n\n[Partial response]\n{report}"
            snapshot_path, = artifacts.glob("agent_1_*.json")
            snapshot = client.read_session_snapshot(snapshot_path)
            assert any(row["role"] == "assistant" and row["content"] == report for row in snapshot["messages"])
        else:
            assert message == error and report not in message
            if review == "provider-failure-after-tool":
                snapshot_path, = artifacts.glob("agent_1_*.json")
                snapshot = client.read_session_snapshot(snapshot_path)
                assert any(row.get("tool_calls") and row["content"] == report for row in snapshot["messages"])
    expected_decision = "review count 42" if expect_report else "review not available"
    assert decision.read_text() == expected_decision + "\n"
