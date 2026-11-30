from __future__ import annotations

import json

import pytest

from opencollab import OpenCollab
from opencollab.adapters.tools.fs import FileReadTool
from tests.support.provider_sdk_http import completion_http_response, http_response, install_sdk_transport


@pytest.mark.parametrize("scenario", ["provider_unavailable", "context_overflow", "budget_exhausted"])
async def test_workflow_tool_choice_fallback_preserves_its_outcome(tmp_path, monkeypatch, scenario):
    monkeypatch.setenv("OPENCOLLAB_BUDGET_NUDGE_MODE", "off")
    monkeypatch.setenv("OPENCOLLAB_WRITE_NUDGE_MODE", "off")
    monkeypatch.setenv("OPENCOLLAB_API_USAGE_LOG", str(tmp_path / "usage.jsonl"))
    billed = scenario == "budget_exhausted"
    provider = "anthropic" if billed else "openai"
    forced = "any" if billed else "required"
    requests = []

    def handler(request):
        body = json.loads(request.content)
        choice = body["tool_choice"]["type"] if billed else body["tool_choice"]
        requests.append(choice)
        if choice == forced:
            reply = {"type": "error", "error": {
                "type": "invalid_request_error", "message": "Unsupported tool_choice", "param": "tool_choice",
            }}
            if billed:
                reply["usage"] = {"input_tokens": 4_999, "output_tokens": 0}
            return http_response(request, 400, json=reply)
        if scenario == "provider_unavailable":
            return http_response(request, 503, json={"error": {
                "type": "service_unavailable", "message": "Inventory server unavailable",
            }})
        if scenario == "context_overflow" and requests.count("auto") == 1:
            return http_response(request, 400, json={"error": {
                "type": "invalid_request_error", "message": "Maximum context length exceeded",
                "code": "context_length_exceeded", "param": "messages",
            }})
        return completion_http_response(request, text="Inventory reconciled.")

    install_sdk_transport(monkeypatch, provider, handler)
    client = OpenCollab(
        tmp_path, provider=provider, model="claude-sonnet-4-6" if billed else "gpt-4o",
        api_key="fixture-only", base_url="https://fixture.invalid/v1",  # pragma: allowlist secret
        config={"wire_protocol": "chat_completions", "llm_stream_chat": False, "llm_max_retries": 0},
    )

    async def workflow(ctx, _inputs):
        return await ctx.agent(
            "Reconcile inventory.", label="inventory", tools=[FileReadTool()], tool_choice="required",
        )

    artifacts = tmp_path / "artifacts"
    result = await client.workflow(workflow, budget=5_000, trace=True, artifacts=artifacts)
    state = OpenCollab.read_session_snapshot(artifacts / "000_inventory.json")["session_state"]
    manifest = json.loads((artifacts / "workflow.json").read_text())

    assert result.ok
    assert result.tokens == manifest["tokens_spent"]
    if billed:
        assert requests == ["any"]
        assert result.tokens == 4_999
        assert result.agent_failures == ()
        assert state["phase"] == "stopped"
        assert state["terminal_reason"].startswith("budget exhausted before model call:")
    elif scenario == "context_overflow":
        assert requests == ["required", "auto", "required", "auto"]
        assert result.output == "Inventory reconciled."
        assert result.tokens == 4 and result.agent_failures == ()
        assert state["phase"] == "done"
    else:
        assert requests == ["required", "auto"]
        assert result.output is None
        failure, = result.agent_failures
        assert failure["status_code"] == 503
        assert failure["provider_error_type"] == "service_unavailable"
        assert [error["status_code"] for error in failure["exception_chain"]] == [503, 400]
        assert state["phase"] == "error"
        assert "Inventory server unavailable" in state["terminal_reason"]
