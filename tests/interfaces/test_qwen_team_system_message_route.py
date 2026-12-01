"""Issue #283: route-scoped folding for strict Chat Completions templates."""

from __future__ import annotations

import json
from pathlib import Path

import httpx
import openai
import pytest

from opencollab import OpenCollab


@pytest.mark.parametrize("prebuilt", [False, True], ids=["dynamic", "prebuilt"])
@pytest.mark.parametrize("fold", [False, True], ids=["default", "folded"])
async def test_team_strict_chat_template_route(tmp_path, monkeypatch, prebuilt, fold):
    requests = []
    client_type = openai.AsyncOpenAI

    def mock_endpoint(request):
        assert str(request.url) == "https://strict-template.invalid/v1/chat/completions"
        body = json.loads(request.content)
        messages = body["messages"]
        roles = [message["role"] for message in messages]
        assert all("_ctx" not in message for message in messages)
        status = 400 if any(role == "system" for role in roles[1:]) else 200
        requests.append((status, roles))
        if status == 400:
            return httpx.Response(400, json={
                "error": {
                    "message": "System message must be at the beginning.",
                    "type": "invalid_request_error",
                },
            })
        return httpx.Response(200, json={
            "id": "mock-1",
            "object": "chat.completion",
            "created": 0,
            "model": body["model"],
            "choices": [{
                "index": 0,
                "message": {"role": "assistant", "content": "OK"},
                "finish_reason": "stop",
            }],
            "usage": {"prompt_tokens": 10, "completion_tokens": 1, "total_tokens": 11},
        })

    clients = []

    def create_client(**kwargs):
        assert kwargs["base_url"] == "https://strict-template.invalid/v1"
        client = client_type(
            **kwargs,
            http_client=httpx.AsyncClient(transport=httpx.MockTransport(mock_endpoint)),
        )
        clients.append(client)
        return client

    monkeypatch.setattr(openai, "AsyncOpenAI", create_client)
    (tmp_path / "AGENTS.md").write_text("Project context fixture.\n", encoding="utf-8")
    example = Path(__file__).resolve().parents[2] / "examples" / "team-issue" / "team.yaml"
    if prebuilt:
        prebuilt_team = tmp_path / "prebuilt.yaml"
        prebuilt_team.write_text(
            example.read_text(encoding="utf-8").replace(
                "file_read, spawn_agent", "file_read, message_agent"
            ),
            encoding="utf-8",
        )
        example = prebuilt_team

    sdk = OpenCollab(
        tmp_path,
        model="qwen-vllm",
        model_routes={
            "qwen-vllm": {
                "model": "Qwen3.5-27B",
                "provider": "openai",
                "wire_protocol": "chat_completions",
                "base_url": "https://strict-template.invalid/v1",
                "api_key": "test-key",  # pragma: allowlist secret
                "fold_startup_system_messages": fold,
            },
        },
        config={"llm_max_retries": 0},
    )
    try:
        result = await sdk.team(
            "Reply OK.",
            config=example,
            prebuild_team=prebuilt,
            use_worktrees=False,
            max_steps=1,
        )
    finally:
        for client in clients:
            await client.close()

    assert len(requests) == 1
    if fold:
        assert requests[0] == (200, ["system", "user"])
        assert result.ok and result.output == "OK"
    else:
        assert requests[0] == (400, ["system", "system", "system", "user"])
        assert not result.ok and result.error is not None
