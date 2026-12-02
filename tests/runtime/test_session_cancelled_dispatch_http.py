"""Cooperative cancellation settles generation before accepting new tools."""

from __future__ import annotations

import asyncio
import json

import pytest

import opencollab
from opencollab.adapters.tools.fs import FileWriteTool
from opencollab.adapters.tools.human import AskUserTool
from opencollab.application.event_bus import EventBus
from opencollab.bootstrap import build_session, load_session
from opencollab.domain.agent import Agent
from opencollab.domain.session import SessionPhase
from opencollab.environments import local_environment
from opencollab.tools import builtin_tools
from tests.support.provider_sdk_http import completion_http_response, http_response, install_sdk_transport
from tests.support.responses_provider_test_support import function_item, message_item
from tests.support.session_runtime_test_support import FakeTracer, tool_call


def _tool_response(request, mode, calls, text):
    body = json.loads(request.content)
    if mode == "anthropic":
        return http_response(request, 200, json={
            "id": "msg_late", "type": "message", "role": "assistant", "model": body["model"],
            "content": [{"type": "text", "text": text}, *[
                {"type": "tool_use", "id": call["id"], "name": call["function"]["name"],
                 "input": json.loads(call["function"]["arguments"])} for call in calls
            ]],
            "stop_reason": "tool_use", "stop_sequence": None,
            "usage": {"input_tokens": 2, "output_tokens": 2},
        })
    if mode == "responses":
        items = [message_item(text), *[
            function_item(call["id"], call["function"]["name"], call["function"]["arguments"])
            for call in calls
        ]]
        response = {
            "id": "resp_late", "object": "response", "status": "completed", "model": body["model"],
            "output": items, "error": None, "incomplete_details": None,
            "usage": {"input_tokens": 2, "output_tokens": 2, "total_tokens": 4},
        }
        events = [
            *[{"type": "response.output_item.done", "output_index": index, "item": item}
              for index, item in enumerate(items)],
            {"type": "response.completed", "response": response},
        ]
        stream = "".join(f"event: {event['type']}\ndata: {json.dumps(event)}\n\n" for event in events)
        return http_response(request, 200, headers={"content-type": "text/event-stream"}, text=stream)
    return http_response(request, 200, json={
        "id": "chat_late", "object": "chat.completion", "created": 1, "model": body["model"],
        "choices": [{"index": 0, "finish_reason": "tool_calls", "message": {
            "role": "assistant", "content": text, "tool_calls": calls,
        }}],
        "usage": {"prompt_tokens": 2, "completion_tokens": 2, "total_tokens": 4},
    })

@pytest.mark.parametrize("mode", ["chat", "responses", "anthropic"])
@pytest.mark.parametrize("kind", ["ask", "write", "text"])
@pytest.mark.parametrize("interrupt_boundary", ["none", "generation", "accepted"])
@pytest.mark.parametrize("restored", [False, True])
async def test_cancelled_generation_preserves_text_usage_and_reusable_native_history(
    tmp_path, monkeypatch, mode, kind, interrupt_boundary, restored,
):
    entered, release, cancel = asyncio.Event(), asyncio.Event(), asyncio.Event()
    requests, questions, events = [], [], []
    tracer = FakeTracer()
    text = "I identified the parser file."
    name = "ask_user" if kind == "ask" else "file_write"
    arguments = {"question": "Which parser?"} if kind == "ask" else {
        "mode": "create", "path": "config.py", "content": "FEATURE_ON = True\n",
    }
    calls = [tool_call("late_call", name, json.dumps(arguments))]
    target = tmp_path / "config.py"
    target.write_text("FEATURE_ON = False\n", encoding="utf-8")
    path = tmp_path / "session.json"

    class AskPolicy:
        async def ask(self, question):
            questions.append(question)
            return "parser.py"

    async def sink(event):
        events.append(event)
        if interrupt_boundary == "accepted" and event.type == "text_delta":
            cancel.set()

    async def handler(request):
        requests.append(json.loads(request.content))
        if len(requests) > 1:
            return completion_http_response(request, text="Completed.")
        entered.set()
        await release.wait()
        if kind == "text":
            return completion_http_response(request, text=text)
        return _tool_response(request, mode, calls, text)

    monkeypatch.setenv("OPENCOLLAB_API_USAGE_LOG", str(tmp_path / "usage.jsonl"))
    monkeypatch.setenv("OPENCOLLAB_BUDGET_NUDGE_MODE", "off")
    monkeypatch.setenv("OPENCOLLAB_WRITE_NUDGE_MODE", "off")
    install_sdk_transport(monkeypatch, "anthropic" if mode == "anthropic" else "openai", handler)
    environment = local_environment(tmp_path)

    def agent():
        return Agent(
            name="writer", system_prompt="Complete the task.",
            model="claude-sonnet-4-6" if mode == "anthropic" else "gpt-4o",
            provider="anthropic" if mode == "anthropic" else "openai",
            api_key="controlled-test", base_url="https://controlled.invalid/v1",  # pragma: allowlist secret
            wire_protocol="responses" if mode == "responses" else "chat_completions",
            tools=[AskUserTool(), *builtin_tools("file_write")],
        )

    session = build_session(
        agent=agent(), env=environment, ask_policy=AskPolicy(), event_sink=EventBus(sink),
        auto_save_path=str(path), tracer=tracer, max_budget_tokens=30_000,
    )
    next_session = session
    await session.add_user_message("Start the task.")
    task = asyncio.create_task(session.run_loop(cancel))
    try:
        await asyncio.wait_for(entered.wait(), 5)
        if interrupt_boundary == "generation":
            cancel.set()
        release.set()
        answer = await asyncio.wait_for(task, 5)
        interrupted = interrupt_boundary != "none"
        skipped = interrupt_boundary == "generation" and kind != "text"
        stopped = interrupted and kind != "text"
        assert session.phase is (SessionPhase.STOPPED if stopped else SessionPhase.DONE)
        assert session.state.terminal_reason == ("interrupted by user" if stopped else "completed")
        assert answer == (text if stopped or kind == "text" else "Completed.")
        assert questions == (["Which parser?"] if kind == "ask" and not skipped else [])
        assert target.read_text(encoding="utf-8") == (
            "FEATURE_ON = True\n" if kind == "write" and not skipped else "FEATURE_ON = False\n"
        )
        expected_steps = 1 if interrupted or kind == "text" else 2
        assert len(requests) == expected_steps
        assert session.used_tokens == 4 * expected_steps
        assert session.step_count == expected_steps
        assert session.state.context_tokens == 2
        assert session._open_tool_call_ids() == []
        results = [message for message in session.messages if message["role"] == "tool"]
        assert [message["tool_call_id"] for message in results] == (
            ["late_call"] if kind != "text" and not skipped else []
        )
        if skipped:
            assert {"role": "assistant", "content": text} in session.messages
            assert all(not message.get("tool_calls") for message in session.messages)
            assert all(not message.get("response_items") for message in session.messages)
            assert all(not message.get("provider_state") for message in session.messages)
            assert [event.type for event in events].count("step_end") == 1
            assert [event.data["reason"] for event in events if event.type == "error"] == ["interrupted by user"]
        assert text in [event.data["content"] for event in events if event.type == "text_delta"]
        traces = [step["payload"] for step in tracer.steps if step["step_type"] == "llm_call"]
        assert traces[0]["content"] == text
        assert traces[0]["usage"]["total_tokens"] == 4
        assert traces[0]["tool_calls"] == (None if kind == "text" else [{
            "id": "late_call", "name": name, "arguments": json.dumps(arguments),
        }])
        snapshot = json.loads(path.read_text(encoding="utf-8"))
        assert snapshot["session_state"]["phase"] == session.phase.value
        assert snapshot["session_state"]["used_tokens"] == session.used_tokens
        assert snapshot["session_state"]["step_count"] == expected_steps
        if restored:
            next_session = load_session(
                str(path), agent=agent(), env=environment, ask_policy=AskPolicy(),
                auto_save_path=str(tmp_path / "restored.json"), max_budget_tokens=30_000,
            )
            assert next_session.messages == session.messages
            assert next_session.used_tokens == session.used_tokens
        await next_session.add_user_message("Continue the conversation.")
        assert await next_session.run_loop() == "Completed."
        assert len(requests) == expected_steps + 1
        assert next_session.used_tokens == 4 * (expected_steps + 1)
        assert next_session._open_tool_call_ids() == []
        if skipped:
            assert "late_call" not in json.dumps(requests[-1])
            assert text in json.dumps(requests[-1])
        receipt = {
            "module": opencollab.__file__,
            "mode": mode, "kind": kind, "interrupt_boundary": interrupt_boundary, "restored": restored,
            "questions": questions, "target": target.read_text(encoding="utf-8"),
            "requests": requests, "stopped_snapshot": snapshot, "traces": tracer.steps,
            "followup_phase": next_session.phase.value, "followup_tokens": next_session.used_tokens,
        }
        (tmp_path / "receipt.json").write_text(json.dumps(receipt, ensure_ascii=True, indent=2), encoding="utf-8")
    finally:
        release.set()
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        if next_session is not session:
            await next_session.aclose()
        await session.aclose()
        await environment.cleanup()


@pytest.mark.parametrize("stop", ["before-answer", "answer-completed", "tool-end"])
async def test_resume_preserves_delivered_human_answer(tmp_path, monkeypatch, stop):
    saved = tmp_path / "session.json"
    recovered = tmp_path / "reopened.json"
    document = tmp_path / "choice.txt"
    requests, questions, completed_answers = [], [], []
    entered, finished, release_observer = asyncio.Event(), asyncio.Event(), asyncio.Event()
    resumed = turn = None
    question = "Which label should I save?"

    def stop_after_answer(owner):
        completed_answers.append(owner.result())
        turn.cancel()

    class AskPolicy:
        def __init__(self, label):
            self.label = label

        async def ask(self, prompt):
            questions.append(prompt)
            if self.label == "blue":
                entered.set()
                if stop == "before-answer":
                    await asyncio.Future()
                if stop == "answer-completed":
                    asyncio.get_running_loop().call_soon(stop_after_answer, asyncio.current_task())
            return self.label

    async def observe(event):
        if stop == "tool-end" and event.type == "tool_end":
            finished.set()
            await release_observer.wait()

    def respond(request):
        messages = json.loads(request.content)["messages"]
        requests.append(messages)
        answers = {row["tool_call_id"]: row["content"] for row in messages if row["role"] == "tool"}
        if "saved-label" in answers:
            return completion_http_response(request, text="Saved the requested label.")
        label = next((value for value in answers.values() if value in {"blue", "red"}), None)
        if label is None:
            identity = "question-first" if len(requests) == 1 else "question-again"
            call = tool_call(identity, "ask_user", json.dumps({"question": question}))
        else:
            call = tool_call("saved-label", "file_write", json.dumps({
                "mode": "create", "path": document.name, "content": label + "\n",
            }))
        return _tool_response(request, "chat", [call], "Working on the label.")

    monkeypatch.setenv("OPENCOLLAB_API_USAGE_LOG", str(tmp_path / "usage.jsonl"))
    monkeypatch.setenv("OPENCOLLAB_BUDGET_NUDGE_MODE", "off")
    monkeypatch.setenv("OPENCOLLAB_WRITE_NUDGE_MODE", "off")
    install_sdk_transport(monkeypatch, "openai", respond)
    environment = local_environment(tmp_path)

    def agent():
        return Agent(
            name="reporter", system_prompt="Save the selected label.", model="gpt-4o", provider="openai",
            api_key=tmp_path.name, base_url="https://fixture.invalid/v1", wire_protocol="chat_completions",
            tools=[AskUserTool(), *builtin_tools("file_write")],
        )

    session = build_session(
        agent=agent(), env=environment, ask_policy=AskPolicy("blue"), event_sink=EventBus(observe),
        auto_save_path=str(saved), max_budget_tokens=30_000,
    )
    try:
        await session.add_user_message("Ask me which label to save.")
        turn = asyncio.create_task(session.run_loop())
        await asyncio.wait_for(entered.wait(), 5)
        if stop == "before-answer":
            turn.cancel()
        if stop == "tool-end":
            await asyncio.wait_for(finished.wait(), 5)
            turn.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(turn, 6)
        assert completed_answers == (["blue"] if stop == "answer-completed" else [])
        await session.aclose()
        persisted = json.loads(saved.read_text())
        before_resume = next(row["content"] for row in persisted["messages"]
                             if row.get("tool_call_id") == "question-first")
        assert persisted["session_state"]["used_tokens"] == 4

        resumed = load_session(
            str(saved), agent=agent(), env=environment, ask_policy=AskPolicy("red"),
            auto_save_path=str(recovered), max_budget_tokens=30_000,
        )
        await resumed.add_user_message("Continue and save the label.")
        assert await asyncio.wait_for(resumed.run_loop(), 8) == "Saved the requested label."
        after_resume = next(row["content"] for row in requests[1] if row.get("tool_call_id") == "question-first")
        assert after_resume == before_resume
        if stop == "before-answer":
            assert "outcome is unknown" in before_resume
            assert document.read_text() == "red\n"
            assert questions == [question, question]
            assert len(requests) == 4
        else:
            assert before_resume == "blue"
            assert document.read_text() == "blue\n"
            assert questions == [question]
            assert len(requests) == 3
        assert json.loads(recovered.read_text())["session_state"]["used_tokens"] == 4 * len(requests)
    finally:
        release_observer.set()
        if turn is not None and not turn.done():
            turn.cancel()
            await asyncio.gather(turn, return_exceptions=True)
        await session.aclose()
        if resumed is not None:
            await resumed.aclose()
        await environment.cleanup()


async def test_cancelled_batch_keeps_completed_file_write_and_serial_order(tmp_path, monkeypatch):
    saved = tmp_path / "session.json"
    document = tmp_path / "report.txt"
    later = tmp_path / "later.txt"
    initial = tmp_path / "inventory.txt"
    initial.write_text("Inventory verified.\n")
    requests, completed_writes = [], []
    tracer = FakeTracer()
    resumed = turn = None

    def stop_after_write(owner):
        completed_writes.append(owner.result())
        turn.cancel()

    class WriteAtBoundary(FileWriteTool):
        async def execute_with_runtime(self, params, runtime):
            result = await super().execute_with_runtime(params, runtime)
            assert document.read_text() == "Complete.\n"
            asyncio.get_running_loop().call_soon(stop_after_write, asyncio.current_task())
            return result

    def respond(request):
        requests.append(json.loads(request.content)["messages"])
        if len(requests) > 1:
            return completion_http_response(request, text="The report is ready.")
        calls = [
            tool_call("read-first", "file_read", json.dumps({"path": initial.name})),
            tool_call("write-report", "file_write", json.dumps({
                "mode": "create", "path": document.name, "content": "Complete.\n",
            })),
            tool_call("write-next", "file_write", json.dumps({
                "mode": "create", "path": later.name, "content": "Next.\n",
            })),
        ]
        return _tool_response(request, "chat", calls, "Writing the report.")

    monkeypatch.setenv("OPENCOLLAB_API_USAGE_LOG", str(tmp_path / "usage.jsonl"))
    monkeypatch.setenv("OPENCOLLAB_BUDGET_NUDGE_MODE", "off")
    monkeypatch.setenv("OPENCOLLAB_WRITE_NUDGE_MODE", "off")
    install_sdk_transport(monkeypatch, "openai", respond)
    environment = local_environment(tmp_path)

    def agent():
        return Agent(
            name="reporter", system_prompt="Save the inventory report.", model="gpt-4o", provider="openai",
            api_key=tmp_path.name, base_url="https://fixture.invalid/v1", wire_protocol="chat_completions",
            tools=[WriteAtBoundary(), *builtin_tools("file_read")],
        )

    session = build_session(
        agent=agent(), env=environment, auto_save_path=str(saved), tracer=tracer, max_budget_tokens=30_000,
    )
    try:
        await session.add_user_message("Save the inventory report.")
        turn = asyncio.create_task(session.run_loop())
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(turn, 6)
        await session.aclose()
        assert len(completed_writes) == 1
        assert document.read_text() == "Complete.\n"
        assert not later.exists()
        persisted = json.loads(saved.read_text())
        rows = [row for row in persisted["messages"] if row["role"] == "tool"]
        assert [row["tool_call_id"] for row in rows] == ["read-first", "write-report", "write-next"]
        assert "Inventory verified." in rows[0]["content"]
        assert rows[1]["content"] == completed_writes[0]
        assert "outcome is unknown" in rows[2]["content"]
        assert persisted["session_state"]["used_tokens"] == 4
        receipts = persisted["session_state"]["loop_checkpoint_results"]
        assert [row["tool_call_id"] for row in receipts] == ["read-first", "write-report"]
        traces = [step["payload"] for step in tracer.steps if step["step_type"] == "tool_exec"]
        assert [trace["tool_call_id"] for trace in traces] == ["read-first", "write-report"]
        assert traces[1]["result"] == completed_writes[0]

        resumed = load_session(str(saved), agent=agent(), env=environment, max_budget_tokens=30_000)
        await resumed.add_user_message("Continue with the report.")
        assert await asyncio.wait_for(resumed.run_loop(), 8) == "The report is ready."
        wire_results = [(row["tool_call_id"], row["content"]) for row in requests[1] if row["role"] == "tool"]
        assert wire_results == [(row["tool_call_id"], row["content"]) for row in rows]
        assert resumed.used_tokens == 8
    finally:
        if turn is not None and not turn.done():
            turn.cancel()
            await asyncio.gather(turn, return_exceptions=True)
        await session.aclose()
        if resumed is not None:
            await resumed.aclose()
        await environment.cleanup()
