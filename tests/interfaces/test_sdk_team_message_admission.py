import asyncio
import json
import subprocess
import threading

import pytest

from opencollab import OpenCollab
from opencollab.adapters.storage import _journal_operation_lock
from opencollab.application.scheduler_types import SchedulerTurnError
from opencollab.bootstrap import build_runtime_context, build_scheduler
from tests.support.provider_sdk_http import completion_http_response, http_response, install_sdk_transport


@pytest.mark.parametrize(
    ("interrupt", "recipient_idle"),
    [(False, False), (True, False), (False, True)],
    ids=["complete", "interrupt-and-continue", "idle-recipient"],
)
async def test_recipient_autosave_keeps_team_message_delivery_responsive(
    tmp_path, monkeypatch, interrupt, recipient_idle,
):
    monkeypatch.setenv("OPENCOLLAB_API_USAGE_LOG", str(tmp_path / "usage.jsonl"))
    monkeypatch.setenv("OPENCOLLAB_BUDGET_NUDGE_MODE", "off")
    monkeypatch.setenv("OPENCOLLAB_WRITE_NUDGE_MODE", "off")
    if recipient_idle:
        subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True, capture_output=True)
        subprocess.run(
            ["git", "-c", "user.name=Tests", "-c", "user.email=tests@example.invalid",
             "-c", "commit.gpgsign=false", "commit", "--allow-empty", "-qm", "Create a table workspace"],
            cwd=tmp_path, check=True, capture_output=True,
        )
    team = tmp_path / "team.yaml"
    team.write_text(
        "entry: lead\nroles:\n"
        "  lead:\n    model: lead-fixture\n    prompt: Summarize the table.\n    tools: []\n"
        "  analyst:\n    model: analyst-fixture\n    prompt: Share the count.\n    tools: [message_agent]\n"
        "topology:\n  lead: []\n  analyst: [lead]\n",
        encoding="utf-8",
    )
    analyst_ready = asyncio.Event()
    send_update = asyncio.Event()
    cancel_turn = asyncio.Event()
    journal_locked = threading.Event()
    release_journal = threading.Event()
    journal_released = threading.Event()
    received_before_journal_release = []
    responsive = []
    leads = []
    notices = []
    update = "The verified table has 17 rows."

    async def handle(request):
        body = json.loads(request.content)
        model = body["model"]
        messages = body["messages"]
        if model == "lead-fixture":
            leads.append(messages[-1]["content"])
            return completion_http_response(request, text=f"Lead reply {len(leads)}")
        if messages[-1]["role"] == "user" and "<team-notice" in messages[-1]["content"]:
            notices.append(messages[-1]["content"])
            return completion_http_response(request, text="Lead stop received.")
        tool_results = [message["content"] for message in messages if message["role"] == "tool"]
        if tool_results:
            assert "Message queued to aid 0." in tool_results[-1]
            received_before_journal_release.append(not journal_released.is_set())
            if interrupt:
                cancel_turn.set()
            release_journal.set()
            return completion_http_response(request, text="Update sent.")
        analyst_ready.set()
        await send_update.wait()
        return http_response(request, 200, json={
            "id": "analyst-update", "object": "chat.completion", "created": 1, "model": model,
            "choices": [{"index": 0, "finish_reason": "tool_calls", "message": {
                "role": "assistant", "content": None, "tool_calls": [{
                    "id": "send-count", "type": "function", "function": {
                        "name": "message_agent", "arguments": json.dumps({
                            "to_role": "lead", "summary": "Verified count", "content": update,
                        }),
                    },
                }],
            }}],
            "usage": {"prompt_tokens": 2, "completion_tokens": 2, "total_tokens": 4},
        })

    install_sdk_transport(monkeypatch, "openai", handle)
    context = build_runtime_context(str(tmp_path), {
        "provider": "openai", "model": "lead-fixture", "api_key": tmp_path.name,
        "base_url": "https://fixture.invalid/v1", "budget": 100_000,
        "wire_protocol": "chat_completions", "llm_stream_chat": False, "llm_max_retries": 0,
    }, trace=False)
    scheduler = build_scheduler(
        context, team_config_path=team, use_worktrees=False, interactive=False,
        prebuild_team=True, save_dir=tmp_path / "sessions", cleanup_timeout=2,
    )
    await scheduler.ensure_team_prebuilt()

    if recipient_idle:
        recipient = scheduler.lead_session
        queue_pending = recipient.state.queue_pending_user_message

        def observe_event_loop():
            responsive.append(not journal_released.is_set())
            release_journal.set()

        def queue_and_probe(message):
            queue_pending(message)
            asyncio.get_running_loop().call_soon(observe_event_loop)

        monkeypatch.setattr(recipient.state, "queue_pending_user_message", queue_and_probe)

    def hold_journal():
        with _journal_operation_lock(scheduler.lead_session.auto_save_path):
            journal_locked.set()
            release_journal.wait(1.0)
            journal_released.set()

    lead, holder = None, None
    analyst = asyncio.create_task(scheduler.run_turn(1, "Send the verified count."))
    try:
        await asyncio.wait_for(analyst_ready.wait(), 3)
        holder = asyncio.create_task(asyncio.to_thread(hold_journal))
        assert await asyncio.to_thread(journal_locked.wait, 3)

        async def wait_for_lead_admission():
            while 0 not in scheduler._message_delivery_tasks and not leads:
                await asyncio.sleep(0)

        if recipient_idle:
            assert scheduler.lead_session.phase.value == "idle"
        else:
            lead = asyncio.create_task(scheduler.run("Summarize the current table.", cancel_event=cancel_turn))
            await asyncio.wait_for(wait_for_lead_admission(), 3)
        send_update.set()
        if interrupt:
            with pytest.raises(SchedulerTurnError, match="interrupted by user"):
                await asyncio.wait_for(lead, 5)
            assert await asyncio.wait_for(analyst, 5) == "Lead stop received."
            while pending := scheduler.lead_session.pending_cleanup_tasks:
                await asyncio.wait_for(asyncio.gather(*pending), 5)
            saved = OpenCollab.read_session_snapshot(scheduler.lead_session.auto_save_path)
            assert saved["session_state"]["phase"] == "stopped"
            queued, = saved["pending_messages"]
            assert queued["message_content"] == update
            assert queued["delivery_status"] == "held_after_cancel"

            leads.clear()
            await asyncio.wait_for(scheduler.run("Summarize the next table."), 5)
        elif lead is not None:
            await asyncio.wait_for(asyncio.gather(lead, analyst), 5)
        else:
            assert await asyncio.wait_for(analyst, 5) == "Update sent."
    finally:
        release_journal.set()
        if holder is not None:
            await holder
        await scheduler.cleanup()
        await asyncio.gather(*(task for task in (lead, analyst) if task is not None), return_exceptions=True)

    assert len(leads) == (1 if recipient_idle else 2)
    if recipient_idle:
        assert update in leads[0]
    elif interrupt:
        assert update in leads[0]
        assert "Summarize the next table." in leads[1]
    else:
        assert "Summarize the current table." in leads[0]
        assert update in leads[1]
    saved = OpenCollab.read_session_snapshot(scheduler.lead_session.auto_save_path)
    assert sum(update in row.get("content", "") for row in saved["messages"]) == 1
    assert not saved.get("pending_messages")
    assert responsive == ([True] if recipient_idle else [])
    assert received_before_journal_release == [not recipient_idle]
    assert len(notices) == int(interrupt)
    if notices:
        assert "interrupted by user" in notices[0]
