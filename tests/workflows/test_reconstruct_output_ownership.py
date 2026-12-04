from __future__ import annotations

import asyncio
import importlib
import threading
from pathlib import Path

import pytest
from filelock import AsyncFileLock

from opencollab import OpenCollab
from opencollab.adapters import _env_local
from opencollab.builtin_workflows import ReconstructionTask, reconstruct, register_task
from opencollab.tools import builtin_tools
from tests.support.worktree_delivery_support import make_repo
from tests.workflows.test_reconstruct_observation_delivery import Model, execute

PROGRAM = """import json
import sys

def solve(x):
    return VALUE

if __name__ == "__main__":
    print(json.dumps([solve(x) for x in json.loads(sys.argv[1])]))
"""
FIRST = PROGRAM.replace("VALUE", "x + 3")
SECOND = PROGRAM.replace("VALUE", "x * 2")


@pytest.fixture
def waiting_for_output_lock(tmp_path, monkeypatch):
    contended = asyncio.Event()
    acquire = AsyncFileLock._acquire
    module = importlib.import_module("opencollab.builtin_workflows.reconstruct")
    monkeypatch.setattr(module, "_OUTPUT_LOCK_ROOT", tmp_path / "locks")

    def observe(lock):
        acquire(lock)
        if not lock.is_locked:
            contended.set()

    monkeypatch.setattr(AsyncFileLock, "_acquire", observe)
    return contended


def launch(workspace: Path, artifacts: Path, filename: str, model: Model, oracle, observations: list):
    async def evaluate(candidate, inputs):
        values = await execute(candidate, inputs, workspace)
        observations.append(values)
        return [{"ok": True, "output": value} for value in values]

    task = ReconstructionTask(
        input_type="integer", input_constraints="Any integer.", function_name="solve",
        workspace=workspace, candidate_file=filename, oracle=oracle, evaluate=evaluate,
        random_inputs=lambda *_: [4, 8], tools=builtin_tools("file_write"),
    )
    return asyncio.create_task(OpenCollab(workspace, model="scripted-local-model").workflow(
        "reconstruct", {"task": register_task(task), "random_share": 1, "early_stop": 1, "max_iterations": 1},
        llm=model, budget=60_000, limit_mode="explicit", trace=False, artifacts=artifacts,
        cleanup_timeout=0.2,
    ))


@pytest.mark.parametrize("layout", ["same-output", "nested-workspace", "separate-outputs"])
async def test_reconstruct_outputs_are_owned_until_each_run_finishes(tmp_path, waiting_for_output_lock, layout):
    workspace = make_repo(tmp_path / "source")
    second_workspace = workspace
    filename_a, filename_b = "candidate.py", "./candidate.py"
    if layout == "nested-workspace":
        second_workspace = workspace / "package"
        second_workspace.mkdir()
        filename_a, filename_b = "package/candidate.py", "candidate.py"
    elif layout == "separate-outputs":
        filename_b = "other.py"
    writing_finished = asyncio.Event()
    first_can_finish = asyncio.Event()
    first_observations, second_observations = [], []

    class First(Model):
        async def complete(self, messages, **kwargs):
            if any(message["role"] == "tool" for message in messages):
                assert (workspace / filename_a).read_text() == FIRST
                writing_finished.set()
                await first_can_finish.wait()
            return await super().complete(messages, **kwargs)

    first = launch(workspace, tmp_path / "a", filename_a, First(filename_a, [FIRST]),
                   lambda x: x + 3, first_observations)
    second = waiting = None
    try:
        await asyncio.wait_for(writing_finished.wait(), 6)
        second = launch(second_workspace, tmp_path / "b", filename_b, Model(filename_b, [SECOND]),
                        lambda x: x * 2, second_observations)
        waiting = asyncio.create_task(waiting_for_output_lock.wait())
        ready, _ = await asyncio.wait({waiting, second}, return_when=asyncio.FIRST_COMPLETED, timeout=7)
        assert ready
        first_can_finish.set()
        result_a, result_b = await asyncio.wait_for(asyncio.gather(first, second), 8)
        assert result_a.ok and result_a.output["promotions"] == 1
        assert result_b.ok and result_b.output["promotions"] == 1
        assert first_observations == [[7, 11]] * 2
        assert second_observations == [[8, 16]] * 2
        assert (waiting in ready) is (layout != "separate-outputs")
        archived = workspace / ".oc_candidates"
        assert (archived / result_a.output["final_program"]).read_text() == FIRST
        assert (second_workspace / ".oc_candidates" / result_b.output["final_program"]).read_text() == SECOND
    finally:
        first_can_finish.set()
        tasks = [task for task in (first, second, waiting) if task is not None]
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


async def test_reconstruct_keeps_output_while_cancelled_write_settles(tmp_path, monkeypatch, waiting_for_output_lock):
    workspace = make_repo(tmp_path / "source")
    (workspace / "candidate.py").write_text(PROGRAM.replace("VALUE", "0"))
    first_entered, first_can_write, write_finished = (threading.Event() for _ in range(3))
    original = _env_local.write_regular_bytes_atomic

    def slow_write(fd, path, target, data, **kwargs):
        if data == FIRST.encode() and not first_entered.is_set():
            first_entered.set()
            assert first_can_write.wait(20)
            try:
                return original(fd, path, target, data, **kwargs)
            finally:
                write_finished.set()
        return original(fd, path, target, data, **kwargs)

    monkeypatch.setattr(_env_local, "write_regular_bytes_atomic", slow_write)
    admitted = asyncio.Event()
    writer_finished_at_admission = []

    class Second(Model):
        async def complete(self, messages, **kwargs):
            if not writer_finished_at_admission:
                writer_finished_at_admission.append(write_finished.is_set())
                admitted.set()
            return await super().complete(messages, **kwargs)

    first = launch(workspace, tmp_path / "a", "candidate.py", Model(sources=[FIRST]), lambda x: x + 3, [])
    second = waiting = started = None
    try:
        assert await asyncio.to_thread(first_entered.wait, 6)
        first.cancel("stop first writer")
        done, _ = await asyncio.wait({first}, timeout=4)
        assert first in done and first.cancelled() and not write_finished.is_set()

        observations = []
        second = launch(workspace, tmp_path / "b", "candidate.py", Second(sources=[SECOND]),
                        lambda x: x * 2, observations)
        waiting = asyncio.create_task(waiting_for_output_lock.wait())
        started = asyncio.create_task(admitted.wait())
        ready, _ = await asyncio.wait({waiting, started}, return_when=asyncio.FIRST_COMPLETED, timeout=7)
        assert ready
        first_can_write.set()
        result_b = await asyncio.wait_for(second, 8)
        assert result_b.ok and result_b.output["promotions"] == 1
        assert waiting in ready and writer_finished_at_admission == [True]
        assert observations == [[8, 16]] * 2
    finally:
        first_can_write.set()
        tasks = [task for task in (first, second, waiting, started) if task is not None]
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


@pytest.mark.parametrize("kind", ["parallel", "pipeline"])
@pytest.mark.parametrize("layout", ["top-level", "nested", "separate-nested"])
async def test_reconstruct_units_share_an_output_in_one_collection(tmp_path, waiting_for_output_lock, kind, layout):
    workspace = make_repo(tmp_path / "source")
    observations = [[], []]
    archive_names = [None, None]

    class OrderedModel(Model):
        async def complete(self, messages, **kwargs):
            if any(message["role"] == "tool" for message in messages):
                await waiting_for_output_lock.wait()
            return await super().complete(messages, **kwargs)

    async def flow(ctx, _inputs):
        async def run(index, oracle):
            async def evaluate(candidate, inputs):
                values = await execute(candidate, inputs, workspace)
                observations[index].append(values)
                return [{"ok": True, "output": value} for value in values]

            task = ReconstructionTask(
                input_type="integer", input_constraints="Any integer.", function_name="solve",
                workspace=workspace, oracle=oracle, evaluate=evaluate, random_inputs=lambda *_: [4, 8],
                tools=builtin_tools("file_write"),
            )
            result = await reconstruct(ctx, {
                "task": register_task(task), "random_share": 1, "early_stop": 1, "max_iterations": 1,
            })
            archive_names[index] = result["final_program"]
            return result["promotions"]

        async def stage(_previous, oracle, index):
            return await run(index, oracle)

        def add(value):
            return value + 3

        def double(value):
            return value * 2

        async def collect():
            if layout == "separate-nested":
                if kind == "parallel":
                    jobs = [ctx.parallel([lambda: run(0, add)]), ctx.parallel([lambda: run(1, double)])]
                else:
                    async def second_stage(_previous, oracle, _index):
                        return await run(1, oracle)

                    jobs = [ctx.pipeline([add], stage), ctx.pipeline([double], second_stage)]
                return [result[0] for result in await asyncio.gather(*jobs)]
            if kind == "parallel":
                return await ctx.parallel([lambda: run(0, add), lambda: run(1, double)])
            return await ctx.pipeline([add, double], stage)

        return await collect() if layout == "top-level" else (await ctx.parallel([collect]))[0]

    result = await OpenCollab(workspace, model="scripted-local-model").workflow(
        flow, llm=OrderedModel(sources=[FIRST, SECOND]), budget=120_000, limit_mode="explicit",
        task_concurrency=2, timeout=8, cleanup_timeout=2, trace=False,
    )
    assert result.status == "completed", result.reason
    assert result.output == [1, 1]
    assert result.tokens == 24
    assert observations == [[[7, 11]] * 2, [[8, 16]] * 2]
    first, second = [workspace / ".oc_candidates" / name for name in archive_names]
    assert first != second
    assert first.read_text() == FIRST
    assert second.read_text() == SECOND
