from __future__ import annotations

import asyncio
import json
import threading
import time

import pytest

from opencollab import OpenCollab
from opencollab.application.session import Session
from opencollab.application.session_run import ENFORCEMENT_ON
from opencollab.application.submit_findings import SubmitFindingsTool
from opencollab.tools import builtin_tools
from tests.support.provider_sdk_http import completion_http_response, http_response, install_sdk_transport

SCOUT_DRAFT = "I read the inventory and have no formatted findings yet."
ACCEPTED_SUMMARY = "Verified inventory subtotal of 42 units."
SUBMISSION = {
    "summary": ACCEPTED_SUMMARY,
    "findings": [{
        "aspect": "inventory",
        "claim": "The subtotal is 42 units.",
        "evidence_anchor": "Inventory subtotal 42 units",
        "verified": True,
        "confidence": "high",
    }],
    "insufficient_evidence": False,
}


@pytest.mark.parametrize("scenario", ["normal", "delayed-checkpoint", "late-submission", "rejected-submission"])
async def test_pipeline_publishes_findings_accepted_before_deadline(tmp_path, monkeypatch, scenario):
    source = tmp_path / "inventory.txt"
    source.write_text("Inventory subtotal 42 units\n")
    report_file = tmp_path / "report.txt"
    artifacts = tmp_path / "artifacts"
    requests, tool_results = [], []
    collect_started = 0.0
    timeout = 2.0
    checkpoint_entered = threading.Event()
    release_checkpoint = threading.Event()
    original_save = Session.save
    original_submit = SubmitFindingsTool.execute_with_runtime

    async def submit(tool, params, runtime):
        if scenario == "late-submission":
            # Keep the loop busy past the deadline so tool acceptance races the timeout waiter.
            time.sleep(max(0, collect_started + timeout + 0.05 - time.monotonic()))
        result = await original_submit(tool, params, runtime)
        tool_results.append((tool.terminal_capture_accepted, time.monotonic()))
        return result

    def save(session, target):
        if scenario == "delayed-checkpoint" and not checkpoint_entered.is_set() and any(
            row.get("tool_call_id") == "submit-inventory" and "Findings accepted" in row["content"]
            for row in session.messages
        ):
            checkpoint_entered.set()
            assert release_checkpoint.wait(10)
        return original_save(session, target)

    def tool_response(request, name, call_id, arguments):
        response = completion_http_response(request, text="").json()
        response["choices"][0] = {
            "index": 0,
            "finish_reason": "tool_calls",
            "message": {"role": "assistant", "content": None, "tool_calls": [{
                "id": call_id,
                "type": "function",
                "function": {"name": name, "arguments": json.dumps(arguments)},
            }]},
        }
        return http_response(request, 200, json=response)

    def respond(request):
        body = json.loads(request.content)
        tools = {row["function"]["name"] for row in body.get("tools", [])}
        if tools == {"submit_findings"}:
            if any(row.get("tool_call_id") == "submit-inventory" for row in body["messages"]):
                requests.append("recovery-followup")
                return completion_http_response(request, text="The submission needs a citation.")
            requests.append("recovery-submission")
            assert "Inventory subtotal 42 units" in json.dumps(body["messages"])
            payload = SUBMISSION
            if scenario == "rejected-submission":
                payload = {**SUBMISSION, "findings": [{**SUBMISSION["findings"][0], "evidence_anchor": ""}]}
            return tool_response(request, "submit_findings", "submit-inventory", payload)
        if "file_read" in tools:
            if any(row.get("tool_call_id") == "read-inventory" for row in body["messages"]):
                requests.append("scout-draft")
                return completion_http_response(request, text=SCOUT_DRAFT)
            requests.append("scout-read")
            return tool_response(request, "file_read", "read-inventory", {"path": source.name})
        requests.append("publication-review")
        return completion_http_response(request, text="Publication review completed.")

    async def flow(ctx, _inputs):
        async def collect(_previous, item, _index):
            nonlocal collect_started
            collect_started = time.monotonic()
            return await ctx.agent(
                f"Read item {item} and verify the subtotal.", label="inventory-scout",
                tools=builtin_tools("file_read", headless=False), timeout=timeout, budget=20_000,
                enforcement_strength=ENFORCEMENT_ON, commit_reserve=5000,
            )

        async def publish(previous, _item, _index):
            if scenario == "delayed-checkpoint":
                assert checkpoint_entered.is_set()
                assert ctx.tokens_remaining() == 10_000
            reviewing = asyncio.create_task(ctx.agent_run(
                f"Review the inventory report for publication.\n{previous}", tools=[], budget=6000,
            ))
            try:
                if scenario == "delayed-checkpoint":
                    done, _ = await asyncio.wait({reviewing}, timeout=0.03)
                    assert not done and "publication-review" not in requests
            finally:
                release_checkpoint.set()
            review = await reviewing
            report_file.write_text(previous)
            return {"review": review.status, "report": previous}

        return await ctx.pipeline(["inventory"], collect, publish)

    monkeypatch.setattr(Session, "save", save)
    monkeypatch.setattr(SubmitFindingsTool, "execute_with_runtime", submit)
    install_sdk_transport(monkeypatch, "openai", respond)
    for name in ("OPENCOLLAB_BUDGET_NUDGE_MODE", "OPENCOLLAB_WRITE_NUDGE_MODE"):
        monkeypatch.setenv(name, "off")
    monkeypatch.setenv("OPENCOLLAB_API_USAGE_LOG", "")

    app = OpenCollab(tmp_path, model="gpt-4o", provider="openai", api_key=tmp_path.name,
                     base_url="https://offline.invalid/v1", config={
                         "wire_protocol": "chat_completions", "llm_stream_chat": False,
                         "llm_max_retries": 0, "max_output_tokens": 128,
                     })
    try:
        result = await app.workflow(flow, concurrency=1, timeout=10,
                                    artifacts=artifacts, trace=False, budget=30_000, limit_mode="explicit")
    finally:
        release_checkpoint.set()

    manifest = json.loads((artifacts / "workflow.json").read_text())
    assert result.status == "completed", result.reason
    assert requests[:3] == ["scout-read", "scout-draft", "recovery-submission"]
    assert requests[3:] == (["recovery-followup", "publication-review"] if scenario == "rejected-submission"
                            else ["publication-review"])
    ((accepted, submitted_at),) = tool_results
    assert accepted is (scenario != "rejected-submission")
    assert (submitted_at >= collect_started + timeout) is (scenario == "late-submission")
    assert result.tokens == manifest["tokens_spent"] == 4 * len(requests)
    assert manifest["evidence_complete"] is True
    assert result.output[0]["review"] == "completed"
    report = report_file.read_text()
    assert report == result.output[0]["report"]
    if scenario in {"normal", "delayed-checkpoint"}:
        assert ACCEPTED_SUMMARY in report
    else:
        assert report == SCOUT_DRAFT
    if scenario == "delayed-checkpoint":
        failure, = result.agent_failures
        assert failure["label"] == "inventory-scout:synth"
        assert failure["exception_type"] == "CallerTimeoutError"
