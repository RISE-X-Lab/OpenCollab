"""Cancellation and paid usage across timed Chat stream reads."""

from __future__ import annotations

import asyncio
import json

import pytest

from opencollab import OpenCollab
from opencollab.adapters.llm.client import LLMClient
from opencollab.adapters.llm.errors import TransientProviderError
from tests.support.provider_sdk_http import install_sdk_transport, provider_http


@pytest.mark.parametrize(("mode", "cancel_during_close"), [
    ("timer-cancel", False),
    ("header-cancel", False),
    ("late-frame-cancel", False),
    ("direct-cancel", False),
    ("timeout-cancel", False),
    ("no-cancel", False),
    ("timer-cancel", True),
    ("header-cancel", True),
])
async def test_chat_usage_frame_cancel_preserves_allowance_for_another_call(
    tmp_path, monkeypatch, mode, cancel_during_close,
):
    mode_requests = []
    accepted_cancellations = []
    caller_errors = []
    reports = {"first": [], "second": []}
    stream_closures = []
    usage_path = tmp_path / "usage.jsonl"
    monkeypatch.setenv("OPENCOLLAB_API_USAGE_LOG", str(usage_path))
    monkeypatch.delenv("OPENCOLLAB_EXTERNAL_PROVIDER_ISOLATION", raising=False)
    http = provider_http("openai")
    loop = asyncio.get_running_loop()
    caller = None
    waiting_for_late_frame = asyncio.Event()
    read_timed_out = asyncio.Event()
    closing = asyncio.Event()
    release_close = asyncio.Event()

    def cancel_first(_done=None):
        accepted_cancellations.append(caller.cancel("withdraw first answer"))

    class ChatStream(http.AsyncByteStream):
        def __init__(self, actor, attempt):
            self.actor = actor
            self.attempt = attempt
            self.disconnect = attempt == 1
            self.total = (27 if actor == "first" else 23) if self.disconnect else (41 if actor == "first" else 19)

        async def __aiter__(self):
            if self.actor == "first" and self.attempt == 1 and mode == "header-cancel":
                await asyncio.sleep(0)
            common = {"id": "chatcmpl-usage-timing", "object": "chat.completion.chunk", "created": 1, "model": "gpt-4o"}
            status = "partial" if self.disconnect else "finished"
            answer = {"role": "assistant", "content": f"{self.actor} {status}"}
            for delta, finish in [(answer, None), ({}, "stop")]:
                choice = {"index": 0, "delta": delta, "finish_reason": finish}
                yield f"data: {json.dumps({**common, 'choices': [choice]})}\n\n".encode()

            direct_iteration = False
            if self.actor == "first" and self.attempt == 1 and mode in {"timer-cancel", "direct-cancel"}:
                chunk_owner = asyncio.current_task()
                direct_iteration = chunk_owner is caller
                if direct_iteration:
                    loop.call_soon(cancel_first)
                else:
                    # The SDK has decoded the usage frame before __anext__ completes.
                    chunk_owner.add_done_callback(cancel_first)
            if self.actor == "first" and self.attempt == 1 and mode == "late-frame-cancel":
                waiting_for_late_frame.set()
                try:
                    await asyncio.Event().wait()
                except asyncio.CancelledError:
                    # The local transport can finish this frame while unwinding.
                    pass
            if self.actor == "first" and self.attempt == 1 and mode == "timeout-cancel":
                try:
                    await asyncio.Event().wait()
                except asyncio.CancelledError:
                    read_timed_out.set()
                    await asyncio.Event().wait()
            usage = {"prompt_tokens": self.total - 7, "completion_tokens": 7, "total_tokens": self.total}
            yield f"data: {json.dumps({**common, 'choices': [], 'usage': usage})}\n\n".encode()

            if self.disconnect:
                if direct_iteration:
                    # Let the queued user cancellation arrive after the paid frame.
                    await asyncio.sleep(0)
                raise http.ReadError("peer reset after the usage frame")
            yield b"data: [DONE]\n\n"

        async def aclose(self):
            if cancel_during_close and self.actor == "first" and self.attempt == 1:
                closing.set()
                await release_close.wait()
            stream_closures.append((self.actor, self.attempt))

    async def handler(request):
        body = json.loads(request.content)
        actor = body["messages"][-1]["content"]
        attempt = mode_requests.count(actor) + 1
        mode_requests.append(actor)
        if mode == "header-cancel" and actor == "first" and attempt == 1:
            opening = asyncio.current_task()
            if opening is caller:
                loop.call_soon(cancel_first)
            else:
                opening.add_done_callback(cancel_first)
        assert body["stream"] and body["stream_options"] == {"include_usage": True}
        return http.Response(200, headers={"content-type": "text/event-stream"}, stream=ChatStream(actor, attempt))

    install_sdk_transport(monkeypatch, "openai", handler)

    if mode == "direct-cancel":
        client = LLMClient(
            model="gpt-4o", api_key=tmp_path.name, base_url="https://fixture.invalid/v1",
            stream_chat=True, first_event_timeout=3, stream_idle_timeout=None,
            max_retries=1, provider_error_time_budget=1.6,
        )
    else:
        client = OpenCollab(
            tmp_path, model="gpt-4o", provider="openai", api_key=tmp_path.name,
            base_url="https://fixture.invalid/v1",
            config={"llm_stream_chat": True, "llm_first_event_timeout": 3,
                    "llm_stream_idle_timeout": 0.25 if mode == "timeout-cancel" else 3,
                    "llm_max_retries": 1, "provider_error_time_budget": 1.6},
        ).create_model_client()

    async with client:
        async def complete(actor):
            try:
                reply = await client.complete(
                    [{"role": "user", "content": actor}],
                    on_usage=lambda usage: reports[actor].append(usage.total_tokens),
                )
            except BaseException as exc:
                if actor == "first":
                    caller_errors.append(exc)
                raise
            return (type(reply).__name__, reply.content)

        caller = asyncio.create_task(complete("first"))
        if mode == "late-frame-cancel":
            await asyncio.wait_for(waiting_for_late_frame.wait(), 2)
            cancel_first()
        if mode == "timeout-cancel":
            await asyncio.wait_for(read_timed_out.wait(), 2)
            cancel_first()
        if cancel_during_close:
            try:
                await asyncio.wait_for(closing.wait(), 2)
                assert caller.cancel("withdraw again during HTTP close")
                await asyncio.sleep(0)
            finally:
                release_close.set()
        done, _ = await asyncio.wait({caller}, timeout=4)
        assert caller in done
        try:
            first = await caller
        except BaseException:
            exc, = caller_errors
            first = (type(exc).__name__, str(exc))
        after_first = client.provider_retry_budget.remaining_seconds
        try:
            second = await complete("second")
        except Exception as exc:
            second = (type(exc).__name__, str(exc))

    ledger = [json.loads(line) for line in usage_path.read_text().splitlines()]
    ledger_history = [
        (record["status"], record["usage"]["total_tokens"], (record.get("error") or {}).get("type"))
        for record in ledger
    ]
    assert len(ledger) == 2
    assert len(stream_closures) == len(mode_requests)
    if mode == "no-cancel":
        assert first == ("LLMResponse", "first finished")
        assert mode_requests == ["first", "first", "second"]
        assert reports == {"first": [68], "second": [23]}
        assert second[0] == "ReadError"
        return

    assert accepted_cancellations == [True]
    assert after_first == 1.6
    assert first == ("CancelledError", "withdraw first answer")
    assert mode_requests == ["first", "second", "second"]
    expected_first = 0 if mode in {"header-cancel", "timeout-cancel"} else 27
    assert reports == {"first": [expected_first] if expected_first else [], "second": [42]}
    assert second == ("LLMResponse", "second finished")
    assert ledger_history == [("error", expected_first, "CancelledError"), ("success", 42, None)]


@pytest.mark.parametrize(
    ("stage", "retries"),
    [("first-chunk", 0), ("stream-idle", 0), ("stream-idle", 1), ("close", 0)],
)
async def test_chat_stage_timeout_retains_reported_usage(tmp_path, monkeypatch, stage, retries):
    usage_path = tmp_path / "usage.jsonl"
    monkeypatch.setenv("OPENCOLLAB_API_USAGE_LOG", str(usage_path))
    monkeypatch.setenv("OPENCOLLAB_PROVIDER_ERROR_TIME_BUDGET", "0")
    monkeypatch.delenv("OPENCOLLAB_EXTERNAL_PROVIDER_ISOLATION", raising=False)
    http = provider_http("openai")
    requests, interrupted, closed, charged = [], [], [], []
    timeout = 0.25

    async def wait_for_timeout(phase):
        try:
            await asyncio.Future()
        except asyncio.CancelledError:
            interrupted.append(phase)

    class ChatStream(http.AsyncByteStream):
        def __init__(self, attempt):
            self.attempt = attempt

        async def __aiter__(self):
            common = {
                "id": f"chatcmpl-inventory-{self.attempt}",
                "object": "chat.completion.chunk",
                "created": 1,
                "model": "gpt-4o",
                "choices": [],
            }
            first = self.attempt == 1
            text = "Initial inventory" if first else "Recounted inventory"
            content = {
                **common,
                "choices": [{"index": 0, "delta": {"role": "assistant", "content": text}, "finish_reason": "stop"}],
            }
            tokens = 37 if first else 43
            usage = {"prompt_tokens": tokens - 6, "completion_tokens": 6, "total_tokens": tokens}
            if first and stage == "first-chunk":
                await wait_for_timeout(stage)
                content["usage"] = usage
            yield f"data: {json.dumps(content)}\n\n".encode()
            if first and stage == "stream-idle":
                await wait_for_timeout(stage)
            if "usage" not in content:
                yield f"data: {json.dumps({**common, 'usage': usage})}\n\n".encode()
            yield b"data: [DONE]\n\n"

        async def aclose(self):
            closed.append(self.attempt)
            if self.attempt == 1 and stage == "close":
                await wait_for_timeout(stage)

    def handle(request):
        body = json.loads(request.content)
        requests.append(request.url.path)
        assert body["stream"] is True
        return http.Response(
            200, headers={"content-type": "text/event-stream"}, stream=ChatStream(len(requests)),
        )

    install_sdk_transport(monkeypatch, "openai", handle)
    app = OpenCollab(
        tmp_path, model="gpt-4o", provider="openai", api_key=__name__, base_url="https://fixture.invalid/v1",
        config={
            "wire_protocol": "chat_completions",
            "llm_stream_chat": True,
            "llm_max_retries": retries,
            "llm_first_event_timeout": timeout if stage == "first-chunk" else 3,
            "llm_stream_idle_timeout": timeout,
        },
    )
    async with app.create_model_client() as client:
        async def complete():
            return await asyncio.wait_for(
                client.complete(
                    [{"role": "user", "content": "Check the inventory."}],
                    on_usage=lambda usage: charged.append(usage.total_tokens),
                ),
                6,
            )

        if stage == "close" or retries:
            response = await complete()
            assert response.content == ("Recounted inventory" if retries else "Initial inventory")
            status, total_tokens = "success", (80 if retries else 37)
            assert response.usage.total_tokens == total_tokens
        else:
            with pytest.raises(TransientProviderError, match=stage) as error:
                await complete()
            status, total_tokens = "error", 37
            assert error.value.usage.total_tokens == total_tokens

    assert requests == ["/v1/chat/completions"] * (retries + 1)
    assert interrupted == [stage]
    assert closed == list(range(1, retries + 2))
    assert charged == [total_tokens]
    ledger, = [json.loads(line) for line in usage_path.read_text().splitlines()]
    assert (ledger["status"], ledger["usage"]["total_tokens"]) == (status, total_tokens)
