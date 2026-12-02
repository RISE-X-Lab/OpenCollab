"""Adopt a candidate from grounded adjudication evidence."""

from __future__ import annotations

import json
import subprocess
import sys

import pytest

from opencollab import OpenCollab
from tests.runtime.test_session_cancelled_dispatch_http import _tool_response
from tests.support.provider_sdk_http import completion_http_response, http_response, install_sdk_transport
from tests.support.session_runtime_test_support import tool_call
from tests.support.worktree_delivery_support import git, make_repo


@pytest.mark.parametrize(
    ("first", "recheck", "winner", "reason"),
    [
        ("unsupported", "unsupported", "B", "contract-evidence-insufficient-default-b"),
        ("other-directory", "other-directory", "B", "contract-evidence-insufficient-default-b"),
        ("contradictory", "unsupported", "A", "contract-b-regression-default-a"),
        ("contradictory", "provider-down", "A", "contract-b-regression-default-a"),
        ("contradictory", "corrected-b", "B", "contract-adjudicated-after-recheck"),
        ("unsupported", "corrected-b", "B", "contract-adjudicated-after-recheck"),
        ("source.py", None, "A", "contract-adjudicated"),
        ("src/source.py", None, "A", "contract-adjudicated"),
        ("a/src/source.py", None, "A", "contract-adjudicated"),
        ("b/src/source.py", None, "A", "contract-adjudicated"),
    ],
)
async def test_duo_uses_evidence_from_each_actual_candidate(tmp_path, monkeypatch, first, recheck, winner, reason):
    workspace = make_repo(tmp_path / "workspace")
    source = workspace / "src" / "source.py"
    source.parent.mkdir()
    source.write_text("def value():\n    return 1\n")
    notes = workspace / "notes" / "source.py"
    notes.parent.mkdir()
    notes.write_text("def value():\n    return 3\n")
    (workspace / "verify.py").write_text("from src.source import value\nassert value() == 3\nprint('PASS')\n")
    git(workspace, "add", ".")
    git(workspace, "-c", "commit.gpgsign=false", "commit", "-qm", "Add source and verifier")
    index = (workspace / ".git" / "index").read_bytes()
    values = {"A": 3 if winner == "A" else 2, "B": 3 if winner == "B" else 2}
    coder_requests = {"A": 0, "B": 0}
    judge_requests, decisions = [], []

    def respond(request):
        messages = json.loads(request.content)["messages"]
        prompt = next(row["content"] for row in messages if row["role"] == "user")
        for role, value in values.items():
            if f"You are candidate {role}," not in prompt:
                continue
            coder_requests[role] += 1
            if any(row["role"] == "tool" for row in messages):
                return completion_http_response(request, text=f"Candidate {role} wrote the source.")
            call = tool_call(f"write-{role}", "file_write", json.dumps({
                "path": "src/source.py", "mode": "create", "overwrite": True,
                "content": f"def value():\n    return {value}\n",
            }))
            return _tool_response(request, "chat", [call], "")

        assert "Candidate evidence" in prompt
        judge_requests.append(prompt)
        claim = first if len(judge_requests) == 1 else recheck
        if claim == "provider-down":
            return http_response(request, 503, json={
                "error": {"message": "Temporary verifier outage", "type": "server_error"},
            })
        corrected = claim == "corrected-b"
        a_path = {
            "unsupported": "README.md", "other-directory": "notes/source.py",
            "contradictory": "src/source.py", "corrected-b": "src/source.py",
        }.get(claim, claim)
        decision = {
            "winner": "B" if corrected or claim == "contradictory" else "A",
            "requirements_complete": True,
            "requirements": [{
                "requirement": "Return the value 3",
                "a_coverage": "not_covered" if corrected else "covered",
                "b_coverage": "covered" if corrected else "not_covered",
                "a_evidence": [f"{a_path} returns {'2' if corrected else '3'}."],
                "b_evidence": [f"src/source.py returns {'3' if corrected else '2'}."],
            }],
            "rationale": "Compare the required return value.",
        }
        decisions.append(decision)
        call = tool_call(f"judge-{len(decisions)}", "structured_output", json.dumps(decision))
        return _tool_response(request, "chat", [call], "")

    usage = tmp_path / "usage.jsonl"
    monkeypatch.setenv("OPENCOLLAB_API_USAGE_LOG", str(usage))
    monkeypatch.setenv("OPENCOLLAB_BUDGET_NUDGE_MODE", "off")
    monkeypatch.setenv("OPENCOLLAB_WRITE_NUDGE_MODE", "off")
    install_sdk_transport(monkeypatch, "openai", respond)
    client = OpenCollab(
        workspace, provider="openai", model="gpt-4o", api_key=tmp_path.name,
        base_url="https://fixture.invalid/v1",
        config={"wire_protocol": "chat_completions", "llm_max_retries": 0, "llm_stream_chat": False},
    )
    evidence_path = tmp_path / "evidence"
    result = await client.workflow(
        "duo", {"goal": "Make value() return 3. The public verifier is verify.py.",
                "candidate_evidence_dir": str(evidence_path)},
        budget=20_000, limit_mode="explicit", trace=False, timeout=20, max_steps=8,
    )
    assert result.ok, result.reason
    output = result.output
    assert output["winner"] == output["adopted"] == winner
    assert output["selection_reason"] == reason
    assert output["judge_result"] == decisions[0 if reason == "contract-b-regression-default-a" else -1]
    assert coder_requests == {"A": 2, "B": 2}
    if recheck is not None:
        finding = "recommended_B_misses_requirement_1" if first == "contradictory" else "missing_changed_path"
        assert f"Validation finding: {finding}" in judge_requests[1]
    else:
        assert len(judge_requests) == 1
    verification = subprocess.run([sys.executable, "-B", "verify.py"], cwd=workspace, check=True, capture_output=True)
    assert verification.stdout == b"PASS\n"
    assert (workspace / ".git" / "index").read_bytes() == index
    assert git(workspace, "worktree", "list", "--porcelain").count("worktree ") == 1
    assert notes.read_text() == "def value():\n    return 3\n"
    evidence, = evidence_path.glob("duo-evidence-*")
    for role, value in values.items():
        diff = (evidence / role / "candidate.diff").read_text()
        assert f"+    return {value}" in diff
    tokens = sum((json.loads(row).get("usage") or {}).get("total_tokens", 0) for row in usage.read_text().splitlines())
    assert output["tokens_spent"] == result.tokens == tokens == 16 + 4 * len(decisions)
