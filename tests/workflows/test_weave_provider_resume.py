"""Resume failed generation and reuse real verification evidence."""

from __future__ import annotations

import asyncio
import json
import shlex
import sys

import pytest

from opencollab import OpenCollab
from opencollab.application.session import Session
from tests.runtime.test_responses_error_usage_http import _payload
from tests.runtime.test_session_cancelled_dispatch_http import _tool_response
from tests.support.provider_sdk_http import (
    completion_http_response,
    http_response,
    install_sdk_transport,
    provider_http,
)
from tests.support.session_runtime_test_support import tool_call


@pytest.mark.parametrize(
    ("attempt", "spent"),
    [
        ("provider-unavailable", 0), ("billed-failure", 37), ("legacy-checked", 0),
        ("provider-rate-limited", 0), ("legacy-rate-limited", 0), ("partial-rate-limited", 4),
        ("preexisting-rate-limited", 0), ("repair-rate-limited", 0),
        ("read-timeout", 0), ("connection-error", 0), ("http-timeout", 0), ("http-conflict", 0),
        ("legacy-read-timeout", 0), ("legacy-connection-error", 0), ("legacy-http-conflict", 0),
        ("legacy-http-timeout", 0),
        ("partial-file", 4), ("partial-shell", 4), ("generated", 8),
        ("preexisting", 0), ("repaired", 8), ("partial-repair", 4), ("repair-unavailable", 0),
    ],
)
async def test_weave_resumes_only_generation_without_work(tmp_path, monkeypatch, attempt, spent):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    inventory = workspace / "inventory.txt"
    preexisting = attempt in {"preexisting", "preexisting-rate-limited"}
    if preexisting:
        inventory.write_text("42\n")
    (workspace / "verify.py").write_text(
        "from pathlib import Path\n"
        "assert Path('inventory.txt').read_text() == '42\\n'\n"
        "print('INVENTORY_VERIFIED')\n",
    )
    usage = tmp_path / "usage.jsonl"
    is_responses = attempt == "billed-failure"
    native_case = attempt.removeprefix("legacy-")
    transport_error = {"read-timeout": "ReadTimeout", "connection-error": "ConnectError"}.get(native_case)
    status_code = {"http-timeout": 408, "http-conflict": 409}.get(
        native_case, 429 if attempt.endswith("-rate-limited") else 503,
    )
    legacy = attempt.startswith("legacy-")
    partial = attempt in {"partial-file", "partial-shell", "partial-rate-limited"}
    repaired_in_first_run = attempt in {"repaired", "partial-repair", "repair-unavailable", "repair-rate-limited"}
    retry_generation = legacy or attempt in {
        "provider-unavailable", "provider-rate-limited", "billed-failure", "repair-unavailable", "repair-rate-limited",
        "read-timeout", "connection-error", "http-timeout", "http-conflict",
    }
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
            retry_generation or preexisting or partial and tool_receipt
            or repaired_in_first_run and len(requests) == 1
            or attempt == "partial-repair" and tool_receipt
        ):
            if is_responses:
                content_type, content = _payload(body, {"kind": "failed"})
                return http_response(request, 200, content=content, headers={"content-type": content_type})
            if transport_error is not None:
                raise getattr(provider_http("openai"), transport_error)("Temporary transport failure", request=request)
            return http_response(request, status_code, json={"error": {
                "message": "Temporarily unavailable",
                "type": "rate_limit_error" if status_code == 429 else "server_error",
            }})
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
        failure = first.agent_failures[0]
        assert failure["status_code"] == (status_code if transport_error is None else None)
        expected_error = {
            "read-timeout": "APITimeoutError", "connection-error": "APIConnectionError",
            "http-timeout": "APIStatusError", "http-conflict": "ConflictError",
        }.get(native_case)
        if status_code == 429:
            expected_error = "RateLimitError"
        if expected_error is not None:
            assert failure["exception_type"] == expected_error
            assert group["result"]["reason"] == f"run failed: {expected_error}"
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
    if legacy:
        group["status"] = "checked"
        group["result"].pop("retryable_without_work", None)

    first_requests = len(requests)
    recovering = True
    repair_on_resume = partial or attempt == "partial-repair"
    resumed = await execute({
        **args, "state": saved, "config": {"max_repair_rounds": len(saved["repair_rounds"]) + int(repair_on_resume)},
    })
    if attempt == "legacy-http-timeout":
        assert resumed.ok and resumed.output["delivery_ok"] is False
        assert len(requests) == first_requests and resumed.tokens == spent == 0
        assert not inventory.exists()
        return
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


@pytest.mark.parametrize("interruption", [
    "generation-deadline", "late-generation-response", "partial-generation-deadline",
    "repair-deadline", "repair-http-timeout", "legacy-zero-step-deadline",
])
async def test_weave_resumes_after_the_solver_stops_before_first_response(tmp_path, monkeypatch, interruption):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    inventory = workspace / "inventory.txt"
    (workspace / "verify.py").write_text(
        "from pathlib import Path\n"
        "inventory = Path('inventory.txt')\n"
        "value = inventory.read_text().strip() if inventory.exists() else 'missing'\n"
        "with Path('checks.txt').open('a') as checks:\n"
        "    checks.write(value + '\\n')\n"
        "assert value == '42'\n"
        "print('INVENTORY_VERIFIED')\n"
    )
    repair_interrupted = interruption.startswith("repair-")
    late = interruption == "late-generation-response"
    partial = interruption == "partial-generation-deadline"
    legacy = interruption == "legacy-zero-step-deadline"
    usage = tmp_path / "usage.jsonl"
    monkeypatch.setenv("OPENCOLLAB_API_USAGE_LOG", str(usage))
    monkeypatch.setenv("OPENCOLLAB_BUDGET_NUDGE_MODE", "off")
    monkeypatch.setenv("OPENCOLLAB_WRITE_NUDGE_MODE", "off")
    resuming = False
    requests = []

    async def respond(request):
        messages = json.loads(request.content)["messages"]
        prompt = next(row["content"] for row in messages if row["role"] == "user")
        repair = prompt.startswith("Repair the failures")
        receipt = any(row["role"] == "tool" for row in messages)
        requests.append((resuming, repair, receipt))
        if not resuming:
            if repair_interrupted and (not repair or interruption == "repair-http-timeout"):
                return http_response(request, 408 if repair else 503, json={"error": {
                    "message": "Temporary service condition",
                }})
            if not partial or receipt:
                try:
                    await asyncio.Event().wait()
                except asyncio.CancelledError:
                    if not late:
                        raise
        if receipt:
            return completion_http_response(request, text="Inventory saved.")
        return _tool_response(request, "chat", [
            tool_call("inventory-write", "file_write", json.dumps({
                "mode": "create", "path": inventory.name, "overwrite": True,
                "content": "41\n" if partial and not resuming else "42\n",
            })),
        ], "")

    install_sdk_transport(monkeypatch, "openai", respond)
    args = {
        "groups": [{"id": "inventory", "prompt": "Write inventory.txt with the audited count."}],
        "check_commands": [{
            "command": f"{shlex.quote(sys.executable)} verify.py", "expected_output": "INVENTORY_VERIFIED",
        }],
    }

    async def run(config, saved=None):
        client = OpenCollab(
            workspace, provider="openai", model="gpt-4o", api_key=tmp_path.name,
            base_url="https://fixture.invalid/v1", config={
                "wire_protocol": "chat_completions", "llm_max_retries": 0, "llm_stream_chat": False,
            },
        )
        options = {**args, "config": config}
        if saved is not None:
            options["state"] = saved
        return await client.workflow(
            "weave", options, budget=20_000, limit_mode="explicit", trace=False,
            run_id="inventory-resume", timeout=15,
        )

    config = {"max_repair_rounds": int(repair_interrupted), "cleanup_seconds": 0.2}
    if repair_interrupted:
        config["repair_timeout"] = 1.25
    else:
        config["agent_seconds"] = 1.75
    add_user_message = Session.add_user_message

    async def wait_after_adding_user_message(self, *args, **kwargs):
        await add_user_message(self, *args, **kwargs)
        await asyncio.Event().wait()

    with monkeypatch.context() as first_turn:
        if legacy:
            first_turn.setattr(Session, "add_user_message", wait_after_adding_user_message)
        first = await run(config)
    assert first.ok and first.metrics["cleanup_quiesced"] and not first.output["delivery_ok"]
    assert first.tokens == (4 if partial or late else 0)
    if repair_interrupted:
        assert requests == [(False, False, False), (False, True, False)]
        repair, = first.output["repair_rounds"]
        assert repair["reason"] == (
            "run failed: APIStatusError" if interruption == "repair-http-timeout" else "timeout"
        )
    elif legacy:
        assert requests == []
        group = first.output["state"]["groups"]["1"]
        assert group["result"]["reason"] == "timeout" and group["result"]["steps"] == 0
        group["status"] = "checked"
        group["result"].pop("retryable_without_work", None)
    else:
        assert requests == ([(False, False, False), (False, False, True)] if partial else [(False, False, False)])
        assert first.output["groups"]["1"]["result"]["reason"] == "timeout"
    assert inventory.exists() is partial
    checks = workspace / "checks.txt"
    assert checks.read_text().splitlines() == (
        ["41", "41"] if partial else ["missing"] * (3 if repair_interrupted else 2)
    )

    checkpoint = tmp_path / "state.json"
    checkpoint.write_text(json.dumps(first.output["state"]))
    saved = json.loads(checkpoint.read_text())
    resuming = True
    resumed = await run({"max_repair_rounds": int(repair_interrupted or partial)}, saved)
    assert resumed.ok and resumed.metrics["cleanup_quiesced"] and resumed.output["delivery_ok"]
    assert [item for item in requests if item[0]] == [(True, partial, False), (True, partial, True)]
    assert inventory.read_text() == "42\n"
    assert checks.read_text().splitlines()[-2:] == (["41", "42"] if partial else ["42", "42"])
    assert resumed.output["verification"]["report"]["checks"][0]["matched"]
    same_generation = (
        resumed.output["groups"]["1"]["result"]["session_id"] == saved["groups"]["1"]["result"]["session_id"]
    )
    assert same_generation is partial
    ledger = [json.loads(line) for line in usage.read_text().splitlines()]
    assert resumed.tokens == 8
    assert resumed.output["total_tokens"] == first.tokens + resumed.tokens == sum(
        (row.get("usage") or {}).get("total_tokens", 0) for row in ledger
    )
