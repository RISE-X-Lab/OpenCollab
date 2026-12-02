from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest

from opencollab import OpenCollab
from opencollab.adapters.candidate_workspace import EnvCandidateWorkspace
from opencollab.adapters.env import LocalEnvironment
from opencollab.adapters.llm.types import LLMResponse, Usage
from opencollab.tools import builtin_tools
from tests.support.provider_sdk_http import completion_http_response, install_sdk_transport
from tests.support.worktree_delivery_support import make_repo


@pytest.mark.asyncio
@pytest.mark.parametrize("composition", ["direct", "gather", "task"])
@pytest.mark.parametrize("kind", ["parallel", "pipeline"])
@pytest.mark.parametrize("capacity", [2, 4])
async def test_wrapped_nested_collection_delivers_queue_output(
    tmp_path, composition, kind, capacity,
):
    delivered = tmp_path / "delivered.txt"
    events = []
    contexts = []

    async def flow(ctx, _inputs):
        contexts.append(ctx)
        queue = asyncio.Queue(maxsize=1)

        async def produce():
            events.append("producer-start")
            await queue.put("first")
            events.append("first-put")
            await queue.put("second")
            events.append("second-put")
            return "produced"

        async def consume():
            events.append("consumer-start")
            values = [await queue.get(), await queue.get()]
            delivered.write_text("\n".join(values))
            return values

        async def stage(_previous, operation, _index):
            return await operation()

        async def group():
            units = [produce, consume]
            operation = ctx.parallel(units) if kind == "parallel" else ctx.pipeline(units, stage)
            if composition == "gather":
                return (await asyncio.gather(operation))[0]
            if composition == "task":
                return await asyncio.create_task(operation)
            return await operation

        return await ctx.parallel([group])

    result = await OpenCollab(tmp_path, model="offline").workflow(
        flow, concurrency=capacity, task_concurrency=capacity, timeout=2, trace=False,
    )

    assert result.status == "completed"
    assert result.output == [["produced", ["first", "second"]]]
    assert delivered.read_text() == "first\nsecond"
    assert events == ["producer-start", "first-put", "consumer-start", "second-put"]
    assert result.metrics["execution_quiesced"] is True
    assert contexts[0]._task_semaphore._value == capacity


@pytest.mark.asyncio
@pytest.mark.parametrize("release_slot_later", [False, True])
async def test_independent_nested_collections_use_the_second_slot(tmp_path, release_slot_later):
    queue = asyncio.Queue(maxsize=1)
    filled = asyncio.Event()
    other_started = asyncio.Event()
    consumer_waiting = asyncio.Event()

    async def flow(ctx, _inputs):
        async def produce():
            if release_slot_later:
                await other_started.wait()
            await queue.put("first")
            filled.set()
            await queue.put("second")
            return "produced"

        async def consume(_previous, _item, _index):
            values = [await queue.get(), await queue.get()]
            (tmp_path / "delivered.txt").write_text("\n".join(values))
            return values

        async def receive():
            await filled.wait()
            consumer_waiting.set()
            return (await ctx.pipeline(["stream"], consume))[0]

        async def combined():
            written, read = await asyncio.gather(ctx.parallel([produce]), receive())
            return [written[0], read]

        async def other():
            other_started.set()
            await consumer_waiting.wait()
            return "finished"

        result = await ctx.parallel([combined, other] if release_slot_later else [combined])
        assert await ctx.parallel([lambda: asyncio.sleep(0, result="next")] * 2) == ["next", "next"]
        return result

    result = await OpenCollab(tmp_path, model="offline").workflow(
        flow, concurrency=2, task_concurrency=2, timeout=5, trace=False,
    )
    expected = [["produced", ["first", "second"]]]
    if release_slot_later:
        expected.append("finished")
    assert result.status == "completed"
    assert result.output == expected
    assert (tmp_path / "delivered.txt").read_text() == "first\nsecond"


@pytest.mark.asyncio
@pytest.mark.parametrize("valid", [False, True])
@pytest.mark.parametrize("layout", ["separate-collections", "allocated-worker"])
async def test_nested_collection_writer_finishes_before_result_delivery(tmp_path, valid, layout):
    required = tmp_path / "metadata.txt"
    summary = tmp_path / "summary.txt"
    artifacts = tmp_path / "artifacts"
    if valid:
        required.write_text("approved")
    check_started = asyncio.Event()
    validation_finished = asyncio.Event()
    writer_started = asyncio.Event()
    writer_waiting = asyncio.Event()
    release_writer = asyncio.Event()
    children = []

    async def check():
        check_started.set()
        await validation_finished.wait()
        return "checked"

    async def write_summary(_previous, content, _index):
        writer_started.set()
        if not validation_finished.is_set():
            writer_waiting.set()
            await release_writer.wait()
        summary.write_text(content)
        return "saved"

    async def validate():
        await check_started.wait()
        try:
            await asyncio.wait_for(writer_started.wait(), 0.15)
        except asyncio.TimeoutError:
            pass
        try:
            return required.read_text()
        finally:
            validation_finished.set()

    async def flow(ctx, _inputs):
        async def combined():
            if layout == "allocated-worker":
                async def stage(previous, item, index):
                    if item == "check":
                        return await check()
                    return await write_summary(previous, item, index)

                children.append(asyncio.create_task(ctx.pipeline(["check", "summary"], stage)))
                return await asyncio.gather(*children, validate())
            children.extend((
                asyncio.create_task(ctx.parallel([check])),
                asyncio.create_task(ctx.pipeline(["summary"], write_summary)),
            ))
            return await asyncio.gather(*children, validate())

        return await ctx.parallel([combined])

    running = asyncio.create_task(OpenCollab(tmp_path, model="offline").workflow(
        flow, task_concurrency=2, timeout=5, cleanup_timeout=2, trace=False, artifacts=artifacts,
    ))
    try:
        await asyncio.wait_for(validation_finished.wait(), 3)
        if writer_waiting.is_set():
            done, _ = await asyncio.wait({running}, timeout=0.1)
            assert not done
            assert not summary.exists()
        release_writer.set()
        result = await asyncio.wait_for(running, 3)
        assert result.status == "completed"
        if not valid:
            expected = [None]
        elif layout == "allocated-worker":
            expected = [[["checked", "saved"], "approved"]]
        else:
            expected = [[["checked"], ["saved"], "approved"]]
        assert result.output == expected
        assert summary.read_text() == "summary"
        assert result.metrics["execution_quiesced"] is True
        manifest = json.loads((artifacts / "workflow.json").read_text())
        assert manifest["evidence_complete"] is True
    finally:
        release_writer.set()
        if not running.done():
            running.cancel()
        await asyncio.gather(running, *children, return_exceptions=True)


@pytest.mark.parametrize("kind", ["parallel", "pipeline"])
@pytest.mark.parametrize("nested", [False, True], ids=["top-level", "nested"])
@pytest.mark.parametrize("uses_agent", [False, True], ids=["python", "agent"])
async def test_collection_worker_finishes_before_workflow_publication(tmp_path, kind, nested, uses_agent):
    summary = tmp_path / "summary.txt"
    artifacts = tmp_path / "artifacts"
    manifest = artifacts / "workflow.json"
    worker_started = asyncio.Event()
    fallback_selected = asyncio.Event()
    release_worker = asyncio.Event()
    collections = []
    requests = []

    class Model:
        async def complete(self, messages, **_kwargs):
            if any(message["role"] == "tool" for message in messages):
                requests.append("saved")
                return LLMResponse(content="Saved report", finish_reason="stop", usage=Usage(3, 1))
            requests.append("write")
            return LLMResponse(finish_reason="tool_calls", usage=Usage(3, 1), tool_calls=[{
                "id": "write-report", "type": "function", "function": {
                    "name": "file_write",
                    "arguments": json.dumps({"path": summary.name, "mode": "create", "content": "summary\n"}),
                },
            }])

    async def flow(ctx, _inputs):
        async def publish():
            worker_started.set()
            await release_worker.wait()
            if uses_agent:
                return await ctx.agent("Write summary.txt with a summary.", tools=builtin_tools("file_write"))
            summary.write_text("summary\n", encoding="utf-8")
            return "saved"

        async def stage(_previous, _item, _index):
            return await publish()

        async def read_metadata():
            await worker_started.wait()
            return (tmp_path / "optional-metadata.txt").read_text(encoding="utf-8")

        async def combined():
            work = ctx.parallel([publish]) if kind == "parallel" else ctx.pipeline(["summary"], stage)
            collection = asyncio.create_task(work)
            collections.append(collection)
            try:
                await asyncio.gather(collection, read_metadata())
            except FileNotFoundError:
                fallback_selected.set()
                return "metadata unavailable"

        return (await ctx.parallel([combined]))[0] if nested else await combined()

    running = asyncio.create_task(OpenCollab(tmp_path, model="test-model").workflow(
        flow, llm=Model(), budget=5_000, limit_mode="explicit", task_concurrency=2,
        timeout=10, cleanup_timeout=2, trace=False, artifacts=artifacts,
    ))
    try:
        await asyncio.wait_for(fallback_selected.wait(), timeout=5)
        done, _ = await asyncio.wait({running}, timeout=0.1)
        assert not done
        assert not summary.exists() and not manifest.exists()
        release_worker.set()
        result = await asyncio.wait_for(running, timeout=5)
        assert result.status == "completed", result.reason
        assert result.output == "metadata unavailable"
        assert summary.read_text(encoding="utf-8") == "summary\n"
        assert result.metrics["execution_quiesced"] is True
        assert requests == (["write", "saved"] if uses_agent else [])
        assert result.tokens == (8 if uses_agent else 0)
        evidence = json.loads(manifest.read_text(encoding="utf-8"))
        assert evidence["evidence_complete"] is True
        assert evidence["tokens_spent"] == result.tokens
        collection, = collections
        assert await collection == (["Saved report"] if uses_agent else ["saved"])
    finally:
        release_worker.set()
        if not running.done():
            running.cancel()
        await asyncio.gather(running, *collections, return_exceptions=True)


@pytest.mark.parametrize("kind", ["parallel", "pipeline"])
async def test_collection_worker_can_wait_for_pending_cleanup(tmp_path, kind):
    async def flow(ctx, _inputs):
        async def wait():
            await ctx.wait_for_pending_cleanup()
            return "ready"

        async def stage(_previous, _item, _index):
            return await wait()

        work = ctx.parallel([wait]) if kind == "parallel" else ctx.pipeline(["summary"], stage)
        return await asyncio.gather(work)

    result = await OpenCollab(tmp_path, model="test-model").workflow(
        flow, task_concurrency=1, timeout=5, cleanup_timeout=2, trace=False,
    )
    assert result.status == "completed", result.reason
    assert result.output == [["ready"]]


@pytest.mark.parametrize("stop", ["complete", "cancel"])
async def test_workflow_owns_detached_nested_worker_on_one_slot(tmp_path, monkeypatch, stop):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    summary = workspace / "summary.txt"
    cleanup_receipt = workspace / "writer-stopped.txt"
    artifacts = tmp_path / "artifacts"
    worker_started = asyncio.Event()
    coordinator_returned = asyncio.Event()
    collections = []
    requests = []

    async def respond(request):
        requests.append(json.loads(request.content)["model"])
        return completion_http_response(request, text="Inventory summary is ready.", output_tokens=5)

    install_sdk_transport(monkeypatch, "openai", respond)
    monkeypatch.setenv("OPENCOLLAB_BUDGET_NUDGE_MODE", "off")
    monkeypatch.setenv("OPENCOLLAB_WRITE_NUDGE_MODE", "off")
    monkeypatch.setenv("OPENCOLLAB_API_USAGE_LOG", str(tmp_path / "usage.jsonl"))

    async def flow(ctx, _inputs):
        async def publish():
            worker_started.set()
            try:
                await coordinator_returned.wait()
                if stop == "cancel":
                    await asyncio.Future()
                await asyncio.wait_for(ctx.wait_for_pending_cleanup(), timeout=1)
                answer = await ctx.agent("Write one inventory summary.", tools=[])
                summary.write_text(answer + "\n", encoding="utf-8")
                return answer
            finally:
                cleanup_receipt.write_text("writer stopped\n", encoding="utf-8")

        async def optional_metadata():
            await worker_started.wait()
            return (workspace / "optional.json").read_text(encoding="utf-8")

        async def coordinate():
            nested = asyncio.create_task(ctx.parallel([publish]))
            collections.append(nested)
            try:
                return await asyncio.gather(nested, optional_metadata())
            except FileNotFoundError:
                return "optional metadata missing"

        result = await ctx.parallel([coordinate])
        coordinator_returned.set()
        return result

    app = OpenCollab(
        workspace, model="offline-model", provider="openai", api_key=tmp_path.name,
        base_url="https://fixture.invalid/v1",
        config={"wire_protocol": "chat_completions", "llm_stream_chat": False, "llm_max_retries": 0},
    )
    running = asyncio.create_task(app.workflow(
        flow, budget=20_000, task_concurrency=1, concurrency=1, timeout=10,
        cleanup_timeout=2, trace=False, artifacts=artifacts,
    ))
    try:
        await asyncio.wait_for(coordinator_returned.wait(), timeout=5)
        nested, = collections
        if stop == "cancel":
            running.cancel()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(asyncio.shield(running), timeout=8)
            assert nested.cancelled() and requests == []
        else:
            result = await asyncio.wait_for(running, timeout=8)
            assert result.ok and result.output == ["optional metadata missing"]
            assert requests == ["offline-model"] and result.tokens == 7
            assert summary.read_text() == "Inventory summary is ready.\n"
            assert await nested == ["Inventory summary is ready."]
            manifest = json.loads((artifacts / "workflow.json").read_text())
            assert manifest["evidence_complete"] is True and manifest["tokens_spent"] == 7
        assert cleanup_receipt.read_text() == "writer stopped\n"
    finally:
        if not running.done():
            running.cancel()
        for collection in collections:
            if not collection.done():
                collection.cancel()
        await asyncio.gather(running, *collections, return_exceptions=True)


@pytest.mark.parametrize("stop", ["caller", "deadline"])
async def test_candidate_cancellation_settles_detached_collection_before_workspace_release(tmp_path, stop):
    workspace = make_repo(tmp_path / "source")
    environment = LocalEnvironment(str(workspace))
    worker_entered = asyncio.Event()
    child_returning = asyncio.Event()
    worker_cleaning = asyncio.Event()
    release_worker = asyncio.Event()
    release_cleanup = asyncio.Event()
    cleanup_receipt = tmp_path / "closed.txt"
    collections = []
    worktrees = []

    async def candidate(child, _inputs):
        path = Path(child.workspace_root)
        worktrees.append(path)

        async def worker():
            worker_entered.set()
            try:
                await release_worker.wait()
            finally:
                worker_cleaning.set()
                await release_cleanup.wait()
                assert (path / "initial.txt").read_text() == "initial\n"
                cleanup_receipt.write_text("closed\n")

        async def read_optional():
            await worker_entered.wait()
            return (path / "optional.txt").read_text()

        collections.append(asyncio.create_task(child.parallel([worker])))
        try:
            await asyncio.gather(collections[0], read_optional())
        except FileNotFoundError:
            child_returning.set()
            return "fallback"

    async def flow(ctx, inputs):
        return await ctx.candidate_workflow(candidate, inputs, label="draft", budget=2_000)

    running = asyncio.create_task(OpenCollab(workspace, model="test-model", environment=environment).workflow(
        flow, candidate_workspace=EnvCandidateWorkspace(environment), budget=10_000, limit_mode="explicit",
        timeout=15 if stop == "caller" else 6, cleanup_timeout=2, trace=False,
    ))
    try:
        await asyncio.wait_for(child_returning.wait(), timeout=5)
        if stop == "caller":
            running.cancel()
        await asyncio.wait_for(worker_cleaning.wait(), timeout=10)
        worktree, = worktrees
        assert worktree.is_dir() and not running.done()
        release_cleanup.set()
        if stop == "caller":
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(asyncio.shield(running), timeout=5)
        else:
            result = await asyncio.wait_for(running, timeout=5)
            assert result.status == "stopped"
            assert result.reason == "timeout"
            assert result.metrics["session_quiesced"] is True
        assert cleanup_receipt.read_text() == "closed\n"
        assert not worktree.exists()
    finally:
        release_worker.set()
        release_cleanup.set()
        await asyncio.gather(running, *collections, return_exceptions=True)
        await environment.cleanup()
