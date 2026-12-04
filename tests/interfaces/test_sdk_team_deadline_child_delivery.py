"""Preserve a finished child's delivery when Team cleanup starts during its save."""

from __future__ import annotations

import asyncio
import errno
import json
import threading
from pathlib import Path

import pytest

from opencollab import OpenCollab
from opencollab.adapters import _env_local
from opencollab.adapters.env import LocalEnvironment
from opencollab.application.scheduler import Scheduler
from opencollab.application.session import Session
from tests.support.provider_sdk_http import completion_http_response, http_response, install_sdk_transport
from tests.support.worktree_delivery_support import apply_and_execute, git, make_repo


@pytest.mark.parametrize("scene", [
    "isolated", "caller-shared", "reviewer-save", "shared-file-read", "slow-shared-file-read", "file-only",
])
async def test_team_delivers_accepted_child_after_deadline_during_save(tmp_path, monkeypatch, scene):
    borrowed = scene in {"caller-shared", "reviewer-save"}
    file_read = scene in {"shared-file-read", "slow-shared-file-read"}
    slow_read = scene == "slow-shared-file-read"
    file_only = scene == "file-only"
    reviewer_outage = not file_read and scene != "reviewer-save"
    shared_role = "    isolation: shared\n" if file_read else ""
    source = make_repo(tmp_path / "source")
    team = tmp_path / "team.yaml"
    team.write_text(
        "entry: lead\nroles:\n"
        "  lead:\n    model: lead-test\n    prompt: Delegate.\n    tools: [spawn_agent]\n"
        "  writer:\n    model: writer-test\n    prompt: Write the report.\n"
        f"{shared_role}    tools: [file_write]\n"
        "  reviewer:\n    model: reviewer-test\n    prompt: Review the report.\n"
        f"{shared_role}    tools: {'[file_read]' if file_read else '[]'}\n"
        "topology:\n  lead: [writer, reviewer]\n  writer: []\n  reviewer: []\n",
        encoding="utf-8",
    )
    usage_log = tmp_path / "usage.jsonl"
    monkeypatch.setenv("OPENCOLLAB_API_USAGE_LOG", str(usage_log))
    monkeypatch.setenv("OPENCOLLAB_BUDGET_NUDGE_MODE", "off")
    monkeypatch.setenv("OPENCOLLAB_WRITE_NUDGE_MODE", "off")
    monkeypatch.delenv("OPENCOLLAB_WORKFLOWS_DIR", raising=False)
    saved = threading.Event()
    reviewer_saved = threading.Event()
    release_save = threading.Event()
    writer_started = asyncio.Event()
    reviewer_cancelled = asyncio.Event()
    file_entered, release_file = threading.Event(), threading.Event()
    abort_entered = asyncio.Event()
    active_environments = []
    requests = []
    schedulers = []
    checkouts = []
    init, save = Scheduler.__init__, Session.save
    read, abort = _env_local.read_regular_text_range_at, Scheduler._abort_session_environments

    def capture_scheduler(scheduler, *args, **kwargs):
        init(scheduler, *args, **kwargs)
        schedulers.append(scheduler)

    def hold_save(session, path):
        if session.agent.name == "writer" and session.phase.value == "done" and not saved.is_set():
            checkouts.append(Path(session.env.workspace))
            saved.set()
            assert release_save.wait(20)
        if (scene == "reviewer-save" and session.agent.name == "reviewer"
                and session.phase.value == "stopped" and not reviewer_saved.is_set()):
            reviewer_saved.set()
            assert release_save.wait(20)
        return save(session, path)

    def hold_read(fd, workspace, path, **kwargs):
        if path == "initial.txt" and not file_entered.is_set():
            file_entered.set()
            assert release_file.wait(20)
        return read(fd, workspace, path, **kwargs)

    async def observe_abort(scheduler, aids, **kwargs):
        for aid in aids:
            session = scheduler._sessions.get(aid)
            if session is not None and session.agent.name == "reviewer" and not abort_entered.is_set():
                assert session.pending_execution_tasks
                active_environments.append(session.env)
                abort_entered.set()
        return await abort(scheduler, aids, **kwargs)

    def tool_response(request, calls):
        payload = completion_http_response(request).json()
        choice, = payload["choices"]
        choice["finish_reason"] = "tool_calls"
        choice["message"].update(content=None, tool_calls=[{
            "id": call_id, "type": "function",
            "function": {"name": name, "arguments": json.dumps(arguments)},
        } for call_id, name, arguments in calls])
        return http_response(request, 200, json=payload)

    async def respond(request):
        body = json.loads(request.content)
        model = body["model"]
        requests.append(model)
        if model == "lead-test":
            assert len(requests) == 1
            return tool_response(request, [
                (role, "spawn_agent", {"role": role, "task": "Work on the report."})
                for role in ("writer", "reviewer")
            ])
        if model == "reviewer-test":
            await writer_started.wait()
            if file_read:
                return tool_response(request, [("read", "file_read", {"path": "initial.txt"})])
            if scene == "reviewer-save":
                try:
                    await asyncio.Event().wait()
                finally:
                    reviewer_cancelled.set()
            return http_response(request, 503, json={"error": {
                "message": "review service unavailable", "type": "service_unavailable",
            }})
        assert model == "writer-test"
        writer_started.set()
        if any(message["role"] == "tool" for message in body["messages"]):
            return completion_http_response(request, text=None if file_only else "Verified report.")
        return tool_response(request, [("write", "file_write", {
            "path": "solution.py", "mode": "create", "content": "print(42)\n",
        })])

    monkeypatch.setattr(Scheduler, "__init__", capture_scheduler)
    monkeypatch.setattr(Session, "save", hold_save)
    if file_read:
        monkeypatch.setattr(_env_local, "read_regular_text_range_at", hold_read)
        monkeypatch.setattr(Scheduler, "_abort_session_environments", observe_abort)
    install_sdk_transport(monkeypatch, "openai", respond)
    caller = LocalEnvironment(str(source)) if borrowed else None
    client = OpenCollab(
        source, environment=caller, provider="openai", model="lead-test", api_key=tmp_path.name,
        base_url="https://fixture.invalid/v1",
        config={"wire_protocol": "chat_completions", "llm_stream_chat": False, "llm_max_retries": 0},
    )
    artifacts = tmp_path / "artifacts"
    run = asyncio.create_task(client.team(
        "Produce the report.", config=team, artifacts=artifacts, trace=True,
        use_worktrees=not borrowed, isolation=None if borrowed else "worktree",
        timeout=8, cleanup_timeout=0.3, budget=100_000,
    ))
    try:
        assert await asyncio.to_thread(saved.wait, 6)
        worktree, = checkouts
        if file_read:
            assert await asyncio.to_thread(file_entered.wait, 6)
            await asyncio.wait_for(abort_entered.wait(), 10)
            assert len(active_environments) == 1 and active_environments[0].revoked
            assert Path(active_environments[0].workspace) == worktree
            if not slow_read:
                release_file.set()
        result = await asyncio.wait_for(asyncio.shield(run), 10)
        expected_tokens = 16 if file_read or file_only else 12
        assert (result.status, result.reason, result.tokens) == ("stopped", "timeout", expected_tokens)
        assert sorted(requests) == ["lead-test", "reviewer-test"] + ["writer-test"] * (3 if file_only else 2)
        assert [(row["label"], row["status_code"]) for row in result.agent_failures] == [
            ("reviewer", 503 if reviewer_outage else None),
        ]
        if scene == "reviewer-save":
            assert reviewer_cancelled.is_set() and reviewer_saved.is_set()
        assert (worktree / "solution.py").read_text(encoding="utf-8") == "print(42)\n"
        usage = [json.loads(line) for line in usage_log.read_text(encoding="utf-8").splitlines()]
        assert sum(row["usage"]["total_tokens"] for row in usage if row["usage"]) == result.tokens

        scheduler, = schedulers
        deferred = scheduler._deferred_turn_cleanup
        assert deferred is not None and not deferred.done()
        release_save.set()
        release_file.set()
        await asyncio.wait_for(asyncio.shield(deferred), 8)
        lead_state = client.read_session_snapshot(next(artifacts.glob("agent_0_*.json")))["session_state"]
        manifest = json.loads((artifacts / "team.json").read_text(encoding="utf-8"))
        assert {row["role"]: row["phase"] for row in manifest["agents"]} == {
            "lead": "stopped", "writer": "done", "reviewer": "error" if reviewer_outage else "stopped",
        }
        assert lead_state["phase"] == "stopped"
        writer, reviewer = lead_state["pending_events"]
        assert writer["status"] == "done"
        if not file_only:
            assert writer["result"].startswith("Verified report.")
        assert reviewer["status"] == "failed"
        if reviewer_outage:
            assert "review service unavailable" in reviewer["error"]
        assert git(source, "worktree", "list", "--porcelain").count("worktree ") == 1
        if caller is not None:
            assert await caller.read_file("solution.py") == "print(42)\n"
        else:
            assert not worktree.exists()
            patch = writer["result"].split("```diff\n", 1)[1].rsplit("\n```", 1)[0]
            apply_and_execute(source, patch)
    finally:
        release_file.set()
        release_save.set()
        if not run.done():
            run.cancel()
        await asyncio.gather(run, return_exceptions=True)
        if caller is not None:
            await caller.cleanup()


@pytest.mark.parametrize(("outcome", "finish_reason"), [
    ("ordinary", "length"),
    ("timeout", "length"),
    ("timeout", "content_filter"),
    ("checkpoint-error", "length"),
])
async def test_team_deadline_preserves_terminal_child_reports(tmp_path, monkeypatch, outcome, finish_reason):
    team = tmp_path / "team.yaml"
    team.write_text(
        "entry: lead\nroles:\n"
        "  lead:\n    model: lead-test\n    prompt: Summarize the reports.\n    tools: [spawn_agent]\n"
        "  healthy:\n    model: healthy-test\n    prompt: Validate the report.\n    tools: []\n"
        "  reporter:\n    model: reporter-test\n    prompt: Count the rows.\n    tools: []\n"
        "  pending:\n    model: pending-test\n    prompt: Verify the rest.\n    tools: []\n"
        "topology:\n  lead: [healthy, reporter, pending]\n  healthy: []\n  reporter: []\n  pending: []\n",
        encoding="utf-8",
    )
    usage_log = tmp_path / "usage.jsonl"
    monkeypatch.setenv("OPENCOLLAB_API_USAGE_LOG", str(usage_log))
    monkeypatch.setenv("OPENCOLLAB_BUDGET_NUDGE_MODE", "off")
    monkeypatch.setenv("OPENCOLLAB_WRITE_NUDGE_MODE", "off")
    monkeypatch.delenv("OPENCOLLAB_WORKFLOWS_DIR", raising=False)
    deadline = outcome != "ordinary"
    terminal_save_started = threading.Event()
    release_save = threading.Event()
    pending_cancelled = asyncio.Event()
    report = "The spreadsheet contains 42 inventory rows."
    healthy_report = "The spreadsheet totals match."
    requests = []
    save = Session.save

    def hold_terminal_save(session, path):
        if (deadline and session.agent.name == "reporter" and session.phase.value == "stopped"
                and not terminal_save_started.is_set()):
            terminal_save_started.set()
            assert release_save.wait(12)
            if outcome == "checkpoint-error":
                raise OSError(errno.ENOSPC, "reporter checkpoint is out of space")
        return save(session, path)

    async def respond(request):
        body = json.loads(request.content)
        model = body["model"]
        requests.append(model)
        if model == "healthy-test":
            return completion_http_response(request, text=healthy_report)
        if model == "reporter-test":
            reply = completion_http_response(request, text=report).json()
            reply["choices"][0]["finish_reason"] = finish_reason
            return http_response(request, 200, json=reply)
        if model == "pending-test":
            if deadline:
                try:
                    await asyncio.Event().wait()
                finally:
                    pending_cancelled.set()
            return completion_http_response(request, text="The final row is complete.")
        assert model == "lead-test"
        replies = [row for row in body["messages"] if row["role"] == "tool"]
        if replies:
            assert [row["tool_call_id"] for row in replies] == ["healthy", "reporter", "pending"]
            return completion_http_response(request, text="\n".join(row["content"] for row in replies))
        reply = completion_http_response(request).json()
        choice, = reply["choices"]
        choice["finish_reason"] = "tool_calls"
        choice["message"].update(content=None, tool_calls=[{
            "id": role, "type": "function", "function": {
                "name": "spawn_agent", "arguments": json.dumps({"role": role, "task": "Review the spreadsheet."}),
            },
        } for role in ("healthy", "reporter", "pending")])
        return http_response(request, 200, json=reply)

    monkeypatch.setattr(Session, "save", hold_terminal_save)
    install_sdk_transport(monkeypatch, "openai", respond)
    client = OpenCollab(
        tmp_path, provider="openai", model="lead-test", api_key=tmp_path.name, base_url="https://fixture.invalid/v1",
        config={"wire_protocol": "chat_completions", "llm_stream_chat": False, "llm_max_retries": 0},
    )
    artifacts = tmp_path / "artifacts"
    run = asyncio.create_task(client.team(
        "Summarize the reports.", config=team, artifacts=artifacts, trace=False, budget=100_000,
        use_worktrees=False, timeout=1.5 if deadline else 8, cleanup_timeout=2,
    ))
    try:
        if deadline:
            assert await asyncio.to_thread(terminal_save_started.wait, 8)
            await asyncio.wait_for(pending_cancelled.wait(), 8)
            release_save.set()
        result = await asyncio.wait_for(asyncio.shield(run), 8)
    finally:
        release_save.set()
        if not run.done():
            run.cancel()
        await asyncio.gather(run, return_exceptions=True)

    expected_tokens = 12 if deadline else 20
    usage = [json.loads(line) for line in usage_log.read_text(encoding="utf-8").splitlines()]
    assert result.tokens == expected_tokens == sum((row.get("usage") or {}).get("total_tokens", 0) for row in usage)
    expected_requests = ["healthy-test", "lead-test", "pending-test", "reporter-test"]
    if not deadline:
        expected_requests.append("lead-test")
    assert sorted(requests) == sorted(expected_requests)
    manifest = json.loads((artifacts / "team.json").read_text(encoding="utf-8"))
    assert {row["role"]: row["phase"] for row in manifest["agents"]} == {
        "lead": "stopped" if deadline else "done",
        "healthy": "done",
        "reporter": "error" if outcome == "checkpoint-error" else "stopped",
        "pending": "stopped" if deadline else "done",
    }
    saved = client.read_session_snapshot(next(artifacts.glob("agent_0_*.json")))
    if deadline:
        assert (result.status, result.reason, result.output) == ("stopped", "timeout", None)
        assert saved["session_state"]["phase"] == "stopped"
        healthy, reporter, pending = saved["session_state"]["pending_events"]
        assert (healthy["status"], healthy["result"]) == ("done", healthy_report)
        assert (reporter["status"], pending["status"]) == ("failed", "failed")
        assert "scheduler cleanup cancelled delegated work" in pending["error"]
        assert report in reporter["result"]
        if outcome == "checkpoint-error":
            assert "reporter checkpoint is out of space" in reporter["error"]
            failure, = [row for row in result.agent_failures if row["label"] == "reporter"]
            assert failure["exception_type"] == "OSError"
        elif finish_reason == "content_filter":
            assert "provider filtered the output" in reporter["error"]
        else:
            assert "output truncated" in reporter["error"]
    else:
        assert result.status == "completed"
        assert healthy_report in result.output
        assert report in result.output
        assert any(row.get("tool_call_id") == "reporter" and report in row["content"] for row in saved["messages"])
