from __future__ import annotations

import json

from opencollab import OpenCollab
from opencollab.adapters.tools.fs import FileReadTool
from tests.support.provider_sdk_http import http_response, install_sdk_transport
from tests.support.responses_provider_test_support import function_item, message_item


async def test_structured_correction_reuses_interrupted_responses_evidence(tmp_path, monkeypatch):
    model = "deepseek-v4-flash"
    observation = "The calibrated measurement is 42 milliseconds."
    partial_answer = "The calibration report is ready, and the recorded method was"
    inventory = tmp_path / "inventory.txt"
    inventory.write_text("Calibrated meter M-7\nStart 100 ms\nEnd 142 ms\n")
    usage_log = tmp_path / "usage.jsonl"
    report_path = tmp_path / "report.json"
    artifacts = tmp_path / "artifacts"
    schema = {
        "type": "object",
        "properties": {"measurement": {"type": "integer"}},
        "required": ["measurement"],
        "additionalProperties": False,
    }
    requests = []
    calls = [
        function_item("read_meter", "file_read", '{"path":"inventory.txt"}'),
        {**function_item("partial_reread", "file_read", '{"path":'), "status": "incomplete"},
    ]

    def handler(request):
        body = json.loads(request.content)
        requests.append(body)
        step = len(requests)
        if step == 1:
            items = [calls[0]]
        elif step == 2:
            items = [
                {**message_item(observation), "id": "msg_measurement", "phase": "commentary"},
                {**message_item(partial_answer), "phase": "final_answer", "status": "incomplete"},
                calls[1],
            ]
        else:
            evidence = json.dumps(body["input"])
            measurement = 42 if observation in evidence and "Calibrated meter M-7" in evidence else 0
            items = [{**message_item(json.dumps({"measurement": measurement})), "phase": "final_answer"}]
        status = "incomplete" if step == 2 else "completed"
        response = {
            "id": f"resp_{step}", "object": "response", "model": model, "status": status, "output": items,
            "error": None, "incomplete_details": {"reason": "max_output_tokens"} if step == 2 else None,
            "usage": {"input_tokens": 120, "output_tokens": 7 + step, "total_tokens": 127 + step},
        }
        if not body["stream"]:
            return http_response(request, 200, json=response)
        events = [
            {"type": "response.output_item.done", "output_index": index, "item": item}
            for index, item in enumerate(items)
        ]
        events.append({"type": f"response.{status}", "response": response})
        return http_response(
            request, 200, headers={"content-type": "text/event-stream"},
            text="".join(f"data: {json.dumps(event)}\n\n" for event in events),
        )

    async def flow(ctx, _inputs):
        report = await ctx.agent(
            "Read the meter inventory and report the calibrated value.",
            schema=schema, tools=[FileReadTool()], label="measurement",
        )
        report_path.write_text(json.dumps(report))
        return report

    install_sdk_transport(monkeypatch, "openai", handler)
    monkeypatch.setenv("OPENCOLLAB_API_USAGE_LOG", str(usage_log))
    monkeypatch.setenv("OPENCOLLAB_BUDGET_NUDGE_MODE", "off")
    monkeypatch.setenv("OPENCOLLAB_WRITE_NUDGE_MODE", "off")
    app = OpenCollab(
        tmp_path, model=model, provider="openai", api_key=tmp_path.name,
        base_url="https://offline.invalid/v1", config={
            "wire_protocol": "responses", "llm_max_retries": 0, "max_output_tokens": 128,
        },
    )
    result = await app.workflow(
        flow, artifacts=artifacts, budget=20_000, concurrency=1, limit_mode="explicit", trace=True, timeout=15,
    )

    manifest = json.loads((artifacts / "workflow.json").read_text())
    assert result.ok, result.reason
    assert len(requests) == 3
    assert result.tokens == manifest["tokens_spent"] == 387
    assert manifest["evidence_complete"] is True
    assert [json.loads(line)["usage"]["total_tokens"] for line in usage_log.read_text().splitlines()] == [128, 129, 130]
    correction = requests[2]
    assert correction["text"]["format"]["schema"] == schema
    results = [row for row in correction["input"] if row.get("type") == "function_call_output"]
    assert len(results) == 1 and results[0]["call_id"] == "read_meter"
    assert all(reading in results[0]["output"] for reading in ("Start 100 ms", "End 142 ms"))
    assert not any(row.get("call_id") == "partial_reread" for row in correction["input"])
    assert result.output == json.loads(report_path.read_text()) == {"measurement": 42}

    exploration_path, correction_path = sorted(artifacts.glob("*_measurement.json"))
    exploration = app.read_session_snapshot(exploration_path)
    corrected = app.read_session_snapshot(correction_path)
    assert [item["session_state"]["used_tokens"] for item in (exploration, corrected)] == [257, 130]
    for snapshot in (exploration, corrected):
        transcript = json.dumps(snapshot["messages"])
        assert observation in transcript and partial_answer in transcript
        assert "partial_reread" not in transcript
    assert any(
        row["role"] == "tool" and "Structured output accepted" in row["content"]
        for row in corrected["messages"]
    )
