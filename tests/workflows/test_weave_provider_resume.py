"""Resume failed generation and reuse real verification evidence."""

from __future__ import annotations

import json
import shlex
import sys

import pytest

from opencollab import OpenCollab
from tests.runtime.test_responses_error_usage_http import _payload
from tests.runtime.test_session_cancelled_dispatch_http import _tool_response
from tests.support.provider_sdk_http import completion_http_response, http_response, install_sdk_transport
from tests.support.session_runtime_test_support import tool_call


@pytest.mark.parametrize(
    ("attempt", "spent"),
    [
        ("provider-unavailable", 0), ("billed-failure", 37), ("legacy-checked", 0),
        ("partial-file", 4), ("partial-shell", 4), ("generated", 8),
        ("preexisting", 0), ("repaired", 8), ("partial-repair", 4), ("repair-unavailable", 0),
    ],
)
async def test_weave_resumes_only_generation_without_work(tmp_path, monkeypatch, attempt, spent):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    inventory = workspace / "inventory.txt"
    if attempt == "preexisting":
        inventory.write_text("42\n")
    (workspace / "verify.py").write_text(
        "from pathlib import Path\n"
        "assert Path('inventory.txt').read_text() == '42\\n'\n"
        "print('INVENTORY_VERIFIED')\n",
    )
    usage = tmp_path / "usage.jsonl"
    is_responses = attempt == "billed-failure"
    partial = attempt in {"partial-file", "partial-shell"}
    repaired_in_first_run = attempt in {"repaired", "partial-repair", "repair-unavailable"}
    retry_generation = attempt in {"provider-unavailable", "billed-failure", "legacy-checked", "repair-unavailable"}
    requests = []
    recovering = False

    def respond(request):
        body = json.loads(request.content)
        messages = body["input"] if is_responses else body["messages"]
        requests.append(messages)
        tool_receipt = any(
            row.get("type") == "function_call_output" or row.get("role") == "tool" for row in messages
        )
        if not recovering and (
            retry_generation or attempt == "preexisting" or partial and tool_receipt
            or repaired_in_first_run and len(requests) == 1
            or attempt == "partial-repair" and tool_receipt
        ):
            if is_responses:
                content_type, content = _payload(body, {"kind": "failed"})
                return http_response(request, 200, content=content, headers={"content-type": content_type})
            return http_response(request, 503, json={
                "error": {"message": "Temporarily unavailable", "type": "server_error"},
            })
        if tool_receipt:
            return completion_http_response(request, text="Inventory saved.")
        tool = "file_write"
        args = {"mode": "create", "path": "inventory.txt", "content": "42\n", "overwrite": True}
        if (partial or attempt == "partial-repair") and not recovering:
            if attempt == "partial-shell":
                tool, args = "bash", {"command": "printf '41\\n' > inventory.txt"}
            else:
                args["content"] = "41\n"
        return _tool_response(request, "responses" if is_responses else "chat", [
            tool_call("inventory-write", tool, json.dumps(args)),
        ], "")

    monkeypatch.setenv("OPENCOLLAB_API_USAGE_LOG", str(usage))
    monkeypatch.setenv("OPENCOLLAB_BUDGET_NUDGE_MODE", "off")
    monkeypatch.setenv("OPENCOLLAB_WRITE_NUDGE_MODE", "off")
    install_sdk_transport(monkeypatch, "openai", respond)
    group_prompt = "Write inventory.txt with the audited count of 42."
    args = {
        "groups": [{"id": "inventory", "prompt": group_prompt}],
        "check_commands": [{
            "command": f"{shlex.quote(sys.executable)} verify.py", "expected_output": "INVENTORY_VERIFIED",
        }],
        "config": {"max_repair_rounds": int(repaired_in_first_run)},
    }

    async def execute(options):
        client = OpenCollab(
            workspace, provider="openai", model="gpt-4o", api_key=tmp_path.name,
            base_url="https://fixture.invalid/v1",
            config={
                "wire_protocol": "responses" if is_responses else "chat_completions",
                "llm_stream_chat": False, "llm_max_retries": 0,
            },
        )
        return await client.workflow(
            "weave", options, budget=20_000, limit_mode="explicit", trace=False, timeout=15,
            run_id="inventory-resume",
        )

    first = await execute(args)
    assert first.ok and first.tokens == spent
    state_file = tmp_path / "state.json"
    state_file.write_text(json.dumps(first.output["state"]))
    saved = json.loads(state_file.read_text())
    group = saved["groups"]["1"]
    assert group["status"] == ("generation_failed" if retry_generation or repaired_in_first_run else "checked")
    assert first.output["delivery_ok"] is (not retry_generation and not partial and attempt != "partial-repair")
    if retry_generation:
        assert not inventory.exists()
        assert group["result"]["steps"] == 1 and group["result"]["output"] is None
        assert group["verification"]["executed"] is True and group["verification"]["ok"] is False
        assert first.agent_failures[0]["status_code"] == 503
    elif partial:
        assert inventory.read_text() == "41\n"
        assert group["result"]["steps"] == 2
        assert group["changed_files"] == ([] if attempt == "partial-shell" else [inventory.name])
    elif attempt == "partial-repair":
        assert inventory.read_text() == "41\n"
        repair, = saved["repair_rounds"]
        assert repair["steps"] == 2 and repair["status"] == "failed"
    else:
        assert inventory.read_text() == "42\n"
    if attempt == "legacy-checked":
        group["status"] = "checked"

    first_requests = len(requests)
    recovering = True
    repair_on_resume = partial or attempt == "partial-repair"
    resumed = await execute({
        **args, "state": saved, "config": {"max_repair_rounds": len(saved["repair_rounds"]) + int(repair_on_resume)},
    })
    assert resumed.ok and resumed.output["delivery_ok"] is True
    assert inventory.read_text() == "42\n"
    additional_tokens = 8 if retry_generation or repair_on_resume else 0
    assert len(requests) - first_requests == additional_tokens // 4
    if additional_tokens:
        next_request = requests[first_requests]
        prompt = next(row["content"] for row in next_request if row.get("role") == "user")
        assert prompt.startswith("Repair the failures" if repair_on_resume else group_prompt)
    assert bool(resumed.output["repair_rounds"]) is (repair_on_resume or repaired_in_first_run)
    assert resumed.tokens == additional_tokens
    ledger = [json.loads(line) for line in usage.read_text().splitlines()] if usage.exists() else []
    assert resumed.output["total_tokens"] == spent + additional_tokens == sum(
        (row.get("usage") or {}).get("total_tokens", 0) for row in ledger
    )
