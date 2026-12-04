from __future__ import annotations

import asyncio
import json
import time

import pytest

from opencollab import OpenCollab
from opencollab.adapters.tools.fs import FileReadTool
from opencollab.adapters.tools.submit import SubmitTool
from opencollab.application import submit_findings
from opencollab.bootstrap import _workflow_runtime_session as runtime_session
from tests.support.provider_sdk_http import completion_http_response, http_response, install_sdk_transport


def _sdk(tmp_path, monkeypatch, respond):
    install_sdk_transport(monkeypatch, "openai", respond)
    monkeypatch.setenv("OPENCOLLAB_API_USAGE_LOG", str(tmp_path / "usage.jsonl"))
    monkeypatch.setenv("OPENCOLLAB_BUDGET_NUDGE_MODE", "off")
    monkeypatch.setenv("OPENCOLLAB_WRITE_NUDGE_MODE", "off")
    return OpenCollab(
        tmp_path, provider="openai", model="gpt-4o", api_key=tmp_path.name,
        base_url="https://fixture.invalid/v1",
        config={"wire_protocol": "chat_completions", "llm_stream_chat": False, "llm_max_retries": 0},
    )

def _reply(request, name, arguments):
    response = completion_http_response(request).json()
    response["choices"][0].update(finish_reason="tool_calls", message={
        "role": "assistant", "content": None,
        "tool_calls": [{
            "id": name + "-inventory", "type": "function",
            "function": {"name": name, "arguments": json.dumps(arguments)},
        }],
    })
    return http_response(request, 200, json=response)

@pytest.mark.parametrize("hold", ["tool_start", "tool_end", None])
async def test_workflow_returns_an_accepted_submission_across_an_observer_timeout(tmp_path, monkeypatch, hold):
    summary = "The intake audit verified 42 complete records."
    submitted, requests = [], []
    events = []
    build = runtime_session.build_session

    def observe_session(**kwargs):
        session = build(**kwargs)

        async def observe(event):
            if event.data.get("tool") == "submit":
                events.append(event.type)
                if event.type == hold:
                    submitted.append(session.state.submitted_summary)
                    await asyncio.Future()

        session.event_bus.subscribe(observe)
        return session

    def respond(request):
        requests.append(request)
        return _reply(request, "submit", {"summary": summary})

    monkeypatch.setattr(runtime_session, "build_session", observe_session)
    app = _sdk(tmp_path, monkeypatch, respond)

    async def flow(ctx, _):
        return await ctx.agent("Audit the intake count.", label="intake", tools=[SubmitTool()], timeout=1.5)

    artifacts = tmp_path / "artifacts"
    result = await app.workflow(flow, budget=20_000, artifacts=artifacts, trace=True, timeout=10, cleanup_timeout=3)
    snapshot_path, = artifacts.glob("*_intake.json")
    snapshot = app.read_session_snapshot(snapshot_path)
    assert len(requests) == 1
    assert result.ok and result.tokens == snapshot["session_state"]["used_tokens"] == 4
    assert ("agent timed out (intake)" in (artifacts / "orchestration.jsonl").read_text()) == (hold is not None)
    assert events == (["tool_start"] if hold == "tool_start" else ["tool_start", "tool_end"])
    if hold == "tool_start":
        assert submitted == [None] and result.output is None
    else:
        assert result.output == summary
        if hold == "tool_end":
            assert submitted == [summary]
            assert snapshot["session_state"]["submitted_summary"] == summary
        else:
            assert snapshot["messages"][-1]["content"] == summary

@pytest.mark.parametrize("late", [False, True], ids=["timely", "late"])
async def test_enforced_scout_retains_file_evidence_and_rejects_a_late_submission(tmp_path, monkeypatch, late):
    source = "North yard has 17 crates."
    (tmp_path / "counts.txt").write_text(source + "\n")
    report = {
        "findings": [{
            "aspect": "yard counts", "claim": "The northwest stock needs a recount.",
            "evidence_anchor": "counts.txt:1", "verified": True, "confidence": "high",
        }],
        "summary": "Warehouse audit complete.", "insufficient_evidence": False,
    }
    timeout = 1.5
    entered = 0.0
    intervals, requests = [], []
    validate = submit_findings.validate

    def validate_report(params, schema):
        errors = validate(params, schema)
        start = time.monotonic()
        if late:
            time.sleep(timeout + 0.1)
        intervals.append((start, time.monotonic()))
        return errors

    def respond(request):
        messages = json.loads(request.content)["messages"]
        if messages[-1]["role"] == "tool":
            assert source in messages[-1]["content"]
            requests.append("submit_findings")
            return _reply(request, "submit_findings", report)
        requests.append("file_read")
        return _reply(request, "file_read", {"path": "counts.txt"})

    monkeypatch.setattr(submit_findings, "validate", validate_report)
    app = _sdk(tmp_path, monkeypatch, respond)

    async def flow(ctx, _):
        nonlocal entered
        entered = time.monotonic()
        return await ctx.agent(
            "Inspect the yard counts.", label="inventory", tools=[FileReadTool()], timeout=timeout,
            enforcement_strength="needs-enforcement", commit_reserve=100,
        )

    artifacts = tmp_path / "artifacts"
    result = await app.workflow(flow, budget=20_000, artifacts=artifacts, trace=True, timeout=10, cleanup_timeout=3)
    [(start, accepted)] = intervals
    assert start < entered + timeout and (accepted >= entered + timeout) is late
    assert result.ok and result.tokens == 8 and requests == ["file_read", "submit_findings"]
    events = [json.loads(line) for line in (artifacts / "orchestration.jsonl").read_text().splitlines()]
    (terminus,) = (event["payload"] for event in events if event["type"] == "commitment_terminus")
    assert terminus["artifact_nonempty"] is True
    if late:
        assert terminus["terminus"] == "chopped" and terminus["evidence_anchor_count"] == 0
        assert source in result.output and report["summary"] not in result.output
    else:
        assert terminus["terminus"] == "voluntary" and terminus["evidence_anchor_count"] == 1
        assert result.output.startswith("Summary: " + report["summary"])
