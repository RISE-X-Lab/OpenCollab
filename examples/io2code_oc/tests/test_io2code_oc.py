"""Offline checks for the IO2Code example: no model, no Docker, no benchmark checkout."""

from __future__ import annotations

import asyncio
import errno
import importlib.util
import io
import json
import os
import py_compile
import shlex
import shutil
import subprocess
import sys
import tarfile
import threading
from pathlib import Path, PurePosixPath
from types import SimpleNamespace
from typing import Any, BinaryIO

import pytest
from io2code_oc.tasks import Task, jsonable, kind_of, outputs_match
from io2code_oc.tools import CheckCandidateTool, DockerCandidateRunner, InProcessCandidateRunner, QueryLog
from io2code_oc.workflow import CANDIDATE_FILE

import opencollab.bootstrap.reconstruct as evaluation
from opencollab.adapters import _docker_snapshot as snapshot
from opencollab.adapters._env_docker import DOCKER_CONTROL_TIMEOUT_SECONDS, DockerEnvironment
from opencollab.adapters._env_process import ProcessResult
from opencollab.builtin_workflows import ReconstructionTask, reconstruct
from opencollab.environments import docker_evaluation_workspace

EXAMPLE_DIR = Path(__file__).resolve().parents[1]
CORRECT_PROGRAM = "def solve(xs):\n    return sum(abs(x) for x in xs)\n"


def _load_main():
    spec = importlib.util.spec_from_file_location("io2code_oc_main", EXAMPLE_DIR / "main.py")
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


class FakeAdapter:
    """Stands in for IO2Code's TaskAdapter: a deterministic stream of fresh list inputs."""

    def __init__(self) -> None:
        self._next = 100

    def get_input_output_examples(self, n: int) -> list[tuple[Any, Any]]:
        out = []
        for _ in range(n):
            self._next += 1
            inp = [self._next, -self._next, 0]
            out.append((inp, sum(abs(x) for x in inp)))
        return out


def fake_task() -> Task:
    return Task(
        name="Sum_Abs",
        function_name="solve",
        input_type="list of integers",
        input_constraints="Valid input is a list of integers.",
        oracle=lambda xs: sum(abs(x) for x in xs),
        held_out=[([1, -2], 3), ([], 0)],
        visible=[([1], 1)],
        kind="list",
        lo=-1000,
        hi=1000,
        is_float=False,
        adapter=FakeAdapter(),
    )


class ScriptedContext:
    """Plays the agent: writes a correct candidate, proposes fresh inputs, spends no tokens."""

    def __init__(self, workspace: Path) -> None:
        self.workspace = workspace
        self._next = 1

    async def phase(self, name: str) -> None:
        pass

    def tokens_spent(self) -> int:
        return 0

    def tokens_remaining(self) -> float:
        return 10**9

    async def agent(self, prompt: str, *, label: str, tools: list[Any], schema: dict | None = None, **_: Any):
        if schema is not None:
            n = int(prompt.split("exactly ")[1].split()[0])
            batch = []
            for _ in range(n):
                self._next += 1
                batch.append([self._next, -3])
            return {"inputs": batch}
        (self.workspace / CANDIDATE_FILE).write_text(CORRECT_PROGRAM, encoding="utf-8")
        return "done"


def test_outputs_match_follows_io2code_rules() -> None:
    assert outputs_match(3, 3) and not outputs_match(3, 4)
    assert outputs_match(0.1 + 0.2, 0.3) and not outputs_match(0.1, 0.2)
    assert outputs_match([1, [2, 3]], [1, [2, 3]]) and not outputs_match([1, 2], [1, 2, 3])
    assert outputs_match(jsonable((1, 2)), [1, 2])
    assert outputs_match(True, True) and not outputs_match(True, 1)
    assert not outputs_match(False, 0) and not outputs_match(1.0, True)
    assert outputs_match({"ok": True}, {"ok": True}) and not outputs_match({"ok": True}, {"ok": 1})
    assert outputs_match({"value": 0.1 + 0.2}, {"value": 0.3})


@pytest.mark.parametrize(
    "actual,expected",
    [
        (float(2**53), 2**53 + 1),
        (float(2**60), 2**60 + 1),
        (1.0000005, 1),
        ([float(2**53), [1.0000005]], [2**53 + 1, [1]]),
    ],
)
def test_integer_expectations_reject_rounded_or_nearby_floats(actual: Any, expected: Any) -> None:
    assert outputs_match(actual, expected) is False


def test_float_expectations_keep_tolerance_and_exact_integer_floats_match() -> None:
    assert outputs_match(float(2**53), 2**53)
    assert outputs_match(1, 1.0000005)
    assert outputs_match([1, [0.1 + 0.2]], [1.0000005, [0.3]])


def test_held_out_scoring_rejects_a_rounded_large_integer(tmp_path: Path) -> None:
    from dataclasses import replace

    main = _load_main()
    task = replace(fake_task(), held_out=[([], 2**53 + 1)])
    program = tmp_path / CANDIDATE_FILE
    program.write_text(f"def solve(xs):\n    return {float(2**53)!r}\n", encoding="utf-8")
    runner = InProcessCandidateRunner()

    score = asyncio.run(main.score_held_out(task, program, runner))
    assert score["passed"] == 0 and score["solved"] is False
    assert "expected 9007199254740993, got 9007199254740992.0" in score["failures"][0]


def test_kind_mapping_covers_io2code_types() -> None:
    assert kind_of("int", None) == "list" and kind_of("2d_bit", None) == "two_lists"
    assert kind_of(None, "pair") == "pair" and kind_of(None, "points_list") == "points"
    assert kind_of(None, "coin_change") == "other" and kind_of("mystery", None) == "other"


def test_binding_runs_the_builtin_workflow_and_records_examples(tmp_path: Path) -> None:
    main = _load_main()
    task = fake_task()
    workspace = tmp_path / "ws"
    workspace.mkdir()
    log = QueryLog()
    runner = InProcessCandidateRunner()
    binding = main.make_reconstruction_task(task, workspace, runner, [], log)
    assert isinstance(binding, ReconstructionTask) and binding.kind == "list"

    out = asyncio.run(reconstruct(ScriptedContext(workspace), {"task": binding, "random_share": 0.5}))
    assert out["stop_reason"] == "early_stop" and out["known_examples"] == 30 == log.count
    assert out["random_inputs"] == 15 and {e["source"] for e in log.entries} == {"agent", "random"}

    score = asyncio.run(main.score_held_out(task, workspace / CANDIDATE_FILE, runner))
    assert score == {"passed": 2, "total": 2, "solved": True, "failures": []}


def test_check_candidate_reports_mismatches(tmp_path: Path) -> None:
    task = fake_task()
    log = QueryLog(entries=[{"input": [1, -2], "output": 3}, {"input": [4], "output": 4}])
    (tmp_path / CANDIDATE_FILE).write_text("def solve(xs):\n    return sum(xs)\n", encoding="utf-8")
    tool = CheckCandidateTool(task, log, tmp_path, InProcessCandidateRunner())
    text = asyncio.run(tool.execute_with_runtime({"path": CANDIDATE_FILE}, runtime=None))
    assert text.startswith("1/2 recorded oracle cases match.") and "expected 3, got -1" in text
    assert "not a file inside the workspace" in asyncio.run(
        tool.execute_with_runtime({"path": "../x.py"}, runtime=None)
    )


def test_crashed_and_skipped_tasks_are_persisted_but_not_treated_as_finished(tmp_path: Path) -> None:
    main = _load_main()
    crashed = main.placeholder_record("Abs_Current", "crashed", "RuntimeError: boom")
    path = main.persist_record(tmp_path, crashed)

    assert path == tmp_path / "Abs_Current" / "result.json"
    stored = json.loads(path.read_text(encoding="utf-8"))
    assert stored["status"] == "crashed" and stored["solved"] is False
    # Both appear in a summary rebuilt from result.json files, but --resume retries them.
    assert main.is_finished(stored) is False
    assert main.is_finished(main.placeholder_record("X", "skipped", "aborted")) is False
    assert main.is_finished({"task": "X", "status": "completed", "solved": True}) is True


def test_readmes_document_the_prerequisites() -> None:
    for name in ("README.md", "README.zh-CN.md"):
        text = (EXAMPLE_DIR / name).read_text(encoding="utf-8")
        assert "IO2CODE_ROOT" in text and "--docker" in text and "main.py" in text and "reconstruct" in text


class ShellEnvironment:
    """Execute trusted fixtures through the container runner's real subprocess command."""

    async def exec_cmd(self, command: str, timeout: int) -> SimpleNamespace:
        result = subprocess.run(command, shell=True, capture_output=True, text=True, timeout=timeout)
        return SimpleNamespace(
            returncode=result.returncode, stdout=result.stdout, stderr=result.stderr, timed_out=False
        )


async def test_overlapping_candidate_checks_use_independent_command_files(tmp_path: Path) -> None:
    program = tmp_path / CANDIDATE_FILE
    program.write_text(CORRECT_PROGRAM, encoding="utf-8")
    waiting, release = asyncio.Event(), asyncio.Event()
    actual_batches = []

    class InterleavedEnvironment(ShellEnvironment):
        calls = 0

        async def exec_cmd(self, command: str, timeout: int) -> SimpleNamespace:
            self.calls += 1
            if self.calls == 1:
                waiting.set()
                await asyncio.wait_for(release.wait(), 5)
            input_file = Path(shlex.split(command)[-2])
            actual_batches.append(json.loads(input_file.read_text(encoding="utf-8")))
            return await super().exec_cmd(command, timeout)

    runner = DockerCandidateRunner(InterleavedEnvironment(), tmp_path, str(tmp_path), sys.executable)
    score_task = asyncio.create_task(_load_main().score_held_out(fake_task(), program, runner))
    try:
        await asyncio.wait_for(waiting.wait(), 5)
        assert await runner.run(program, "solve", [[1, -2]]) == [{"ok": True, "output": 3}]
        release.set()
        assert await score_task == {"passed": 2, "total": 2, "solved": True, "failures": []}
        assert actual_batches == [[[1, -2]], [[1, -2], []]]
        assert not list((tmp_path / ".oc_runner").iterdir())
    finally:
        release.set()
        if not score_task.done():
            score_task.cancel()
        await asyncio.gather(score_task, return_exceptions=True)


@pytest.mark.parametrize("row_count", [0, 1, 3])
async def test_candidate_checks_reject_incomplete_or_extra_results(tmp_path: Path, row_count: int) -> None:
    program = tmp_path / CANDIDATE_FILE
    program.write_text(CORRECT_PROGRAM, encoding="utf-8")
    task = fake_task()

    class MiscountedRunner:
        async def run(self, program, function_name, inputs):
            return [{"ok": True, "output": 3}] * row_count

    runner = MiscountedRunner()
    log = QueryLog(entries=[{"input": inputs, "output": expected} for inputs, expected in task.held_out])
    tool = CheckCandidateTool(task, log, tmp_path, runner)
    with pytest.raises(RuntimeError, match=rf"returned {row_count} results for 2 inputs"):
        await _load_main().score_held_out(task, program, runner)
    with pytest.raises(RuntimeError, match=rf"returned {row_count} results for 2 inputs"):
        await tool.execute_with_runtime({"path": CANDIDATE_FILE}, runtime=None)


@pytest.mark.parametrize(
    "stage", ["selection", "short-result", "missing-result", "invalid-result", "transport", "launch"],
)
async def test_paper_active_keeps_run_evidence_on_evaluation_failure(tmp_path, monkeypatch, stage):
    from opencollab import OpenCollab
    from opencollab.adapters._env_local import LocalEnvironment
    from tests.workflows.test_reconstruct_observation_delivery import Model

    main = _load_main()
    held_out_runs = []

    class OfflineClient(OpenCollab):
        async def workflow(self, *args, **kwargs):
            return await super().workflow(
                *args, **kwargs, llm=Model(CANDIDATE_FILE, [CORRECT_PROGRAM]), limit_mode="explicit",
            )

    class TestEnvironment:
        async def setup(self, mount_dir: str):
            self.environment = LocalEnvironment(mount_dir)
            return self.environment.workspace

        def __getattr__(self, name):
            return getattr(self.environment, name)

    class ScoringRunner:
        def __init__(self, _environment, workspace):
            self.workspace = workspace

            class ResultEnvironment(ShellEnvironment):
                async def exec_cmd(self, command, timeout):
                    argv = shlex.split(command)
                    if Path(argv[-4]).resolve() != workspace.resolve() / CANDIDATE_FILE:
                        return await super().exec_cmd(command, timeout)
                    if stage == "launch":
                        missing = workspace / "absent-interpreter"
                        command = f"cd {shlex.quote(argv[1])} && {shlex.join([str(missing), *argv[4:]])}"
                    result = await super().exec_cmd(command, timeout)
                    output = Path(argv[-1])
                    if stage == "missing-result":
                        output.unlink()
                    elif stage == "invalid-result":
                        output.write_text("{", encoding="utf-8")
                    elif stage == "transport":
                        raise OSError(errno.EIO, "Could not retrieve held-out results")
                    return result

            self.native = DockerCandidateRunner(ResultEnvironment(), workspace, str(workspace), sys.executable)

        def for_reconstruction(self, *_args):
            return self

        async def run(self, program, function_name, inputs):
            if program.resolve() == (self.workspace / CANDIDATE_FILE).resolve():
                held_out_runs.append(program)
                rows = await self.native.run(program, function_name, inputs)
                return rows[:1] if stage == "short-result" else rows
            if stage == "selection":
                raise OSError(errno.EIO, "Could not evaluate archived candidate")
            return await self.native.run(program, function_name, inputs)

    monkeypatch.setattr(main, "OpenCollab", OfflineClient)
    monkeypatch.setattr(main, "load_task", lambda _name: fake_task())
    monkeypatch.setattr(main, "docker_environment", lambda _image: TestEnvironment())
    monkeypatch.setattr(main, "DockerCandidateRunner", ScoringRunner)
    record = await main.run_task(
        "Sum_Abs", tmp_path, mode="paper-active", docker_image="fixture", budget=60_000, max_steps=10,
        max_queries=2, max_rounds=1, protocol={"random_share": 1, "early_stop": 1, "max_iterations": 1},
    )

    assert record["status"] == "crashed" and not record["solved"] and not main.is_finished(record)
    assert record["held_out_passed"] == "-" and record["tokens"] == 12
    program = tmp_path / "Sum_Abs" / "ws" / CANDIDATE_FILE
    assert program.read_text(encoding="utf-8") == CORRECT_PROGRAM
    if stage == "selection":
        assert not held_out_runs
        assert record["candidate"] is None and "Could not evaluate archived candidate" in record["reason"]
    else:
        assert held_out_runs == [program]
        assert record["candidate"] == CORRECT_PROGRAM
        expected = {
            "short-result": "candidate evaluator returned 1 results for 2 inputs",
            "missing-result": "candidate evaluator did not produce a result file",
            "invalid-result": "candidate evaluator produced invalid JSON results",
            "transport": "Could not retrieve held-out results",
            "launch": "candidate evaluator did not start",
        }
        assert expected[stage] in record["reason"]


async def test_container_runner_scores_a_crash_in_candidate_code(tmp_path: Path) -> None:
    program = tmp_path / CANDIDATE_FILE
    program.write_text("raise ValueError('candidate could not load')\n", encoding="utf-8")
    runner = DockerCandidateRunner(ShellEnvironment(), tmp_path, str(tmp_path), sys.executable)
    assert await runner.run(program, "solve", [1, 2]) == [
        {"ok": False, "error": "ValueError: candidate could not load"},
    ] * 2


class FixtureDocker(DockerEnvironment):
    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.runtime_images: set[str] = set()
        self.snapshots: list[str] = []
        self.archive_inputs: list[BinaryIO] = []

    async def setup(self, mount_dir: str | None = None) -> str:
        assert mount_dir is None
        self._container_id = "c" * 64
        return self._container_id

    async def exec_cmd(self, cmd: str, timeout: float = 120.0, *, input_bytes: bytes | None = None):
        result = subprocess.run(
            ["sh", "-ec", cmd], cwd=self.workspace, input=input_bytes, capture_output=True, timeout=timeout,
        )
        return ProcessResult(result.returncode, result.stdout, result.stderr).to_exec_result()

    async def _contained_file_path(self, path: str) -> str:
        assert Path(path).resolve().is_relative_to(self.workspace)
        return path

    async def _resolve_write_target(self, target: str, **kwargs) -> str:
        path = Path(target)
        parent = path.parent.resolve()
        assert parent.is_relative_to(self.workspace)
        return str(parent / path.name)

    async def _docker(
        self, *args: str, timeout: float = 120.0, input_bytes: bytes | None = None, input_file: BinaryIO | None = None,
    ):
        if args[0] == "commit":
            assert args[-2] == self._container_id
            self.runtime_images.add(args[-1])
            self.snapshots.append(args[-1])
            return ProcessResult(0, b"fixture image", b"")
        if args[:2] == ("image", "rm"):
            self.runtime_images.remove(args[-1])
            return ProcessResult(0, b"", b"")
        if args[0] == "exec":
            command = args[args.index(self._container_id) + 1:]
            if command[0] == "chown":
                assert command[-1] == self.workspace
                command = (*command[:2], "--", command[2], command[-1])
        else:
            assert args[0] == "cp"
            source, destination = args[-2:]
            if source != "-":
                shutil.copyfile(source.split(":", 1)[1], destination)
                return ProcessResult(0, b"", b"")
            assert destination == f"{self._container_id}:{self.workspace}"
            assert input_bytes is None
            assert input_file is not None and input_file.tell() == 0
            self.archive_inputs.append(input_file)
            command = ("tar", "-xf", "-", "-C", self.workspace)
        result = subprocess.run(command, input=input_bytes, stdin=input_file, capture_output=True, timeout=timeout)
        return ProcessResult(result.returncode, result.stdout, result.stderr)

    async def cleanup(self) -> None:
        self._container_id = None


@pytest.mark.parametrize("dirty", [False, True], ids=["clean", "staged-and-working-changes"])
@pytest.mark.parametrize("entry", ["run", "run_archive"])
async def test_reconstruction_runner_imports_archived_candidate_at_original_container_path(
    tmp_path, dirty, entry,
) -> None:
    workspace = tmp_path / "source"
    workspace.mkdir()
    container_workspace = tmp_path / "private checkout"
    container_workspace.mkdir()
    (container_workspace / "image-only.txt").write_text("old image contents")
    (tmp_path / "prefix").mkdir()

    def git(*args: str) -> str:
        return subprocess.check_output(["git", "-C", str(workspace), *args], text=True).strip()

    git("init", "-q")
    rates = workspace / "rates"
    rates.mkdir()
    (rates / "value.txt").write_text("17")
    os.link(rates / "value.txt", rates / "alias.txt")
    (workspace / "active_rates").symlink_to(tmp_path / "prefix" / ".." / container_workspace.name / "rates")
    note = workspace / "notes.txt"
    note.write_text("committed")
    git("add", ".")
    git("-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
        "-c", "commit.gpgsign=false", "commit", "-qm", "Regional rates")
    git("-c", "tag.gpgsign=false", "tag", "v1")
    if dirty:
        note.write_text("staged")
        git("add", "notes.txt")
        note.write_text("working")
    original_index = (workspace / ".git" / "index").read_bytes()
    (workspace / CANDIDATE_FILE).write_text("def solve(size):\n    return -1\n")
    candidates = workspace / ".oc_candidates"
    candidates.mkdir()
    program = candidates / "iter_001.py"
    program.write_text('''from pathlib import Path
import subprocess

def solve(size):
    assert not Path("image-only.txt").exists()
    assert not Path(".oc_candidates").exists()
    assert "archived_candidate" in Path("active_rates/../candidate.py").read_text()
    version = subprocess.check_output(["git", "describe", "--tags", "--dirty"], text=True).strip()
    target = Path("active_rates/value.txt")
    value = int(target.read_text())
    target.write_text("31")
    assert Path("rates/alias.txt").read_text() == "31"
    return [value, version, "x" * size]

# archived_candidate
''')
    live = FixtureDocker(image="fixture", workspace=str(container_workspace))
    live_id = await live.setup()
    environments = []

    def new_environment(image):
        environment = FixtureDocker(image=image, workspace=str(container_workspace))
        environments.append(environment)
        return environment

    runner = DockerCandidateRunner(live, workspace, str(container_workspace), sys.executable)
    evaluator = runner.for_reconstruction(CANDIDATE_FILE, new_environment)

    assert await getattr(evaluator, entry)(program, "solve", [1_100_000]) == [
        {"ok": True, "output": [17, "v1-dirty" if dirty else "v1", "x" * 1_100_000]},
    ]
    assert (workspace / CANDIDATE_FILE).read_text() == "def solve(size):\n    return -1\n"
    assert (rates / "value.txt").read_text() == (rates / "alias.txt").read_text() == "17"
    assert (workspace / ".git" / "index").read_bytes() == original_index
    assert [environment._image for environment in environments] == live.snapshots
    assert len(environments) == 1 and environments[0]._container_id is None
    archive_input, = environments[0].archive_inputs
    assert archive_input.closed
    assert not live.runtime_images and live._container_id == live_id


async def test_managed_workflow_evaluates_without_copying_the_source_checkout(tmp_path, monkeypatch) -> None:
    from opencollab import OpenCollab
    from opencollab.builtin_workflows import register_task
    from opencollab.tools import builtin_tools
    from tests.support.worktree_delivery_support import git, make_repo
    from tests.workflows.test_reconstruct_observation_delivery import Model

    workspace = make_repo(tmp_path / "source")
    guest = tmp_path / "original guest path"
    guest.mkdir()
    rates = workspace / "rates"
    rates.mkdir()
    (rates / "value.txt").write_text("17", encoding="utf-8")
    (workspace / "active").symlink_to(guest / "rates", target_is_directory=True)
    git(workspace, "add", "active", "rates")
    git(workspace, "-c", "commit.gpgsign=false", "commit", "-qm", "Record regional values")
    original_index = (workspace / ".git" / "index").read_bytes()
    program = """import json
from pathlib import Path
import subprocess
import sys

assert not subprocess.check_output(["git", "--no-optional-locks", "status", "--porcelain", "--", "active"])
print(json.dumps([value + int(Path("active/value.txt").read_text()) for value in json.loads(sys.argv[1])]))
"""
    copy2 = shutil.copy2

    def copy(src, dst, *args, **kwargs):
        if Path(src) == rates / "value.txt":
            raise OSError(errno.ENOSPC, "native evaluation directory is full")
        return copy2(src, dst, *args, **kwargs)

    monkeypatch.setattr(shutil, "copy2", copy)
    monkeypatch.setattr(evaluation, "DockerEnvironment", FixtureDocker)
    candidates = []

    async def evaluate(candidate: Path, inputs):
        candidates.append(candidate)
        assert candidate.name == CANDIDATE_FILE and candidate.read_text(encoding="utf-8") == program
        async with docker_evaluation_workspace(
            workspace, candidate, CANDIDATE_FILE, image="fixture", execution_workspace=str(guest),
        ) as (container, path):
            result = await container.exec_cmd(shlex.join((sys.executable, path, json.dumps(inputs))))
            assert result.returncode == 0, result.stderr
        candidate.write_text("Discard this evaluation's temporary copy.", encoding="utf-8")
        return [{"ok": True, "output": value} for value in json.loads(result.stdout)]

    binding = ReconstructionTask(
        input_type="integer", input_constraints="Any integer.", function_name="solve", workspace=workspace,
        oracle=lambda x: x + 17, evaluate=evaluate, stage_workspace=False, random_inputs=lambda *_: [4, 8],
        tools=builtin_tools("file_write"),
    )
    result = await OpenCollab(workspace, model="fixture").workflow(
        "reconstruct", {"task": register_task(binding), "random_share": 1, "early_stop": 1, "max_iterations": 1},
        llm=Model(sources=[program]), budget=60_000, limit_mode="explicit", trace=False,
    )
    assert result.ok and result.output["promotions"] == 1, result.reason
    assert len(set(candidates)) == 2 and all(not path.exists() for path in candidates)
    assert (workspace / ".oc_candidates" / result.output["final_program"]).read_text() == program
    assert (workspace / CANDIDATE_FILE).read_text() == program
    assert (workspace / ".git" / "index").read_bytes() == original_index


@pytest.mark.parametrize("owned_source", [False, True], ids=["local-checkout", "docker-source"])
async def test_sdk_evaluation_workspace_preserves_absolute_link_and_candidate(
    tmp_path, monkeypatch, owned_source,
) -> None:
    workspace = tmp_path / "checkout"
    workspace.mkdir()
    guest = tmp_path / "evaluation path"
    guest.mkdir()
    rates = workspace / "rates"
    rates.mkdir()
    source_value = rates / "value.txt"
    source_value.write_text("17")
    link = workspace / "active"
    link.symlink_to(guest / "rates")
    candidate = workspace / "src" / "program.py"
    candidate.parent.mkdir()
    candidate.write_text("print(-1)\n")
    (workspace / "package").symlink_to(guest / "src")
    subprocess.run(["git", "init", "-q", workspace], check=True)
    subprocess.run(["git", "-C", workspace, "add", "active", "rates"], check=True)
    subprocess.run([
        "git", "-C", workspace, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.test",
        "-c", "commit.gpgsign=false", "commit", "-qm", "Record rates",
    ], check=True)
    subprocess.run(["git", "-C", workspace, "-c", "tag.gpgsign=false", "tag", "v1"], check=True)
    index = (workspace / ".git" / "index").read_bytes()
    archive_dir = workspace / ".oc_candidates"
    archive_dir.mkdir()
    archived = archive_dir / "best.py"
    implementation = archive_dir / "implementation.py"
    archived.symlink_to(implementation.name)
    implementation.write_text('''from pathlib import Path
import subprocess

assert "archived evaluator" in Path("active/../src/program.py").read_text()
assert not Path(".oc_candidates").exists()
version = subprocess.check_output(["git", "describe", "--tags", "--dirty"], text=True).strip()
value = Path("active/value.txt")
print(value.read_text(), version)
value.write_text("99")
# archived evaluator
''')
    monkeypatch.setattr(evaluation, "DockerEnvironment", FixtureDocker)
    source = None
    options = {"image": "fixture", "execution_workspace": str(guest)}
    if owned_source:
        source = FixtureDocker(image="fixture", workspace=str(guest))
        await source.setup()
        source.host_workspace = str(workspace)
        options = {"source": source}

    async with docker_evaluation_workspace(workspace, archived, "package/program.py", **options) as (env, program):
        assert program == str(guest / "package" / "program.py")
        archive_input, = env.archive_inputs
        assert archive_input.closed
        result = await env.exec_cmd(shlex.join((sys.executable, program)))
        assert result.returncode == 0, result.stderr
        assert result.stdout.strip() == "17 v1"
        assert (guest / "rates" / "value.txt").read_text() == "99"
    assert env._container_id is None
    if source is not None:
        assert len(source.snapshots) == 1
        assert not source.runtime_images
        assert source._container_id is not None
    assert candidate.read_text() == "print(-1)\n"
    assert source_value.read_text() == "17"
    assert (workspace / ".git" / "index").read_bytes() == index


@pytest.mark.parametrize("candidate", ["src/PROGRAM.py", "published/PROGRAM.py"])
def test_docker_evaluation_archive_preserves_source_path_spellings(tmp_path, monkeypatch, candidate) -> None:
    guest = PurePosixPath("/opt/project data")
    rates = tmp_path / "rates"
    rates.mkdir()
    (rates / "value.txt").write_text("17")
    normalized = rates / "caf\u00e9.txt"
    normalized.write_text("31")
    candidate_directory = tmp_path / "Src"
    candidate_directory.mkdir()
    (candidate_directory / "program.py").write_text("print(11)\n")
    (tmp_path / "published").symlink_to(guest / "src")
    (tmp_path / "absolute_rates").symlink_to(guest / "Rates")
    (tmp_path / "relative_rates").symlink_to("Rates/Value.txt")
    (tmp_path / "unicode_rates").symlink_to("rates/cafe\u0301.txt")
    (tmp_path / "external").symlink_to("/opt/other project/Rates")
    (tmp_path / "missing").symlink_to("rates/Absent.txt")
    programs = tmp_path / ".oc_candidates"
    programs.mkdir()
    program = programs / "best.py"
    program.write_text("print(42)\n")
    spellings = {
        tmp_path / "Rates": rates,
        rates / "Value.txt": rates / "value.txt",
        rates / "cafe\u0301.txt": normalized,
        tmp_path / "src": candidate_directory,
        candidate_directory / "PROGRAM.py": candidate_directory / "program.py",
    }
    lstat = Path.lstat
    monkeypatch.setattr(Path, "lstat", lambda path: lstat(spellings.get(path, path)))

    with io.BytesIO() as data:
        workspace_archive = snapshot._evaluation_workspace_archive(
            data, tmp_path, program, PurePosixPath(candidate), execution_workspace=guest,
            exclude=lambda path: path.is_relative_to(programs),
        )
        with tarfile.open(fileobj=data, mode="r:") as archive:
            assert archive.getmember("absolute_rates").linkname == str(guest / "Rates")
            assert archive.getmember("relative_rates").linkname == "Rates/Value.txt"
            assert archive.getmember("unicode_rates").linkname == "rates/cafe\u0301.txt"
            assert archive.getmember("external").linkname == "/opt/other project/Rates"
            assert archive.getmember("missing").linkname == "rates/Absent.txt"
            for name, link in {
                "Rates": "rates", "rates/Value.txt": "value.txt", "rates/cafe\u0301.txt": normalized.name,
                "src": "Src", "Src/PROGRAM.py": "program.py",
            }.items():
                member = archive.getmember(name)
                assert member.issym() and member.linkname == link
            names = archive.getnames()
            assert names.count("Src/program.py") == 1
            assert "src/PROGRAM.py" not in names and "rates/Absent.txt" not in names
            if workspace_archive.deferred_program is not None:
                assert workspace_archive.candidate == PurePosixPath("Src/program.py")
                staged = workspace_archive.deferred_program
            else:
                staged = "Src/program.py"
            file = archive.extractfile(staged)
            assert file is not None
            assert file.read() == b"print(42)\n"
    assert (candidate_directory / "program.py").read_text() == "print(11)\n"


def test_docker_evaluation_archive_keeps_distinct_directory_entries(tmp_path) -> None:
    source = tmp_path / "Rates.txt"
    source.write_text("17")
    separate = tmp_path / "rates.txt"
    if separate.exists():
        pytest.skip("requires a case-sensitive source filesystem")
    os.link(source, separate)
    (tmp_path / "value").symlink_to(separate.name)
    program = tmp_path / "candidate.py"
    program.write_text("print(42)\n")
    with io.BytesIO() as data:
        snapshot._evaluation_workspace_archive(
            data, tmp_path, program, PurePosixPath(program.name), execution_workspace=PurePosixPath("/workspace"),
            exclude=lambda _path: False,
        )
        with tarfile.open(fileobj=data, mode="r:") as archive:
            assert not archive.getmember(source.name).issym()
            assert not archive.getmember(separate.name).issym()
            assert archive.getmember("value").linkname == separate.name


@pytest.mark.parametrize("ambiguous", [False, True], ids=["indexed-directory", "two-indexed-spellings"])
def test_evaluation_archive_uses_indexed_spelling_for_a_shared_source_entry(tmp_path, monkeypatch, ambiguous) -> None:
    from tests.support.worktree_delivery_support import git, make_repo

    workspace = make_repo(tmp_path / "checkout")
    git(workspace, "config", "core.ignorecase", "true")
    indexed = workspace / "Rates"
    indexed.mkdir()
    (indexed / "Value.txt").write_text("17")
    git(workspace, "add", "Rates/Value.txt")
    index_path = workspace / ".git" / "index"
    temporary = indexed.rename(workspace / "temporary")
    rates = temporary.rename(workspace / "rates")
    temporary_file = (rates / "Value.txt").rename(rates / "temporary")
    physical_file = temporary_file.rename(rates / "value.txt")
    if ambiguous:
        stable = rates / "stable.txt"
        stable.write_text("31")
        oid = git(workspace, "hash-object", "-w", str(stable)).strip()
        git(workspace, "update-index", "--add", "--cacheinfo", f"100644,{oid},rates/stable.txt")
    original_index = index_path.read_bytes()
    program = tmp_path / "candidate.py"
    program.write_text("print(42)\n")
    spellings = {workspace / "Rates": rates, rates / "Value.txt": physical_file}
    lstat = Path.lstat
    monkeypatch.setattr(Path, "lstat", lambda path: lstat(spellings.get(path, path)))

    with io.BytesIO() as data:
        workspace_archive = snapshot._evaluation_workspace_archive(
            data, workspace, program, PurePosixPath(program.name), execution_workspace=PurePosixPath("/workspace"),
            exclude=lambda _path: False,
        )
        expected = [(PurePosixPath("rates/value.txt"), PurePosixPath("rates/Value.txt"))]
        if not ambiguous:
            expected.append((PurePosixPath("rates"), PurePosixPath("Rates")))
        assert workspace_archive.index_moves == tuple(expected)
        with tarfile.open(fileobj=data, mode="r:") as archive:
            assert archive.getmember("rates/Value.txt").linkname == "value.txt"
            if not ambiguous:
                assert archive.getmember("Rates").linkname == "rates"
    assert index_path.read_bytes() == original_index
    assert physical_file.read_text() == "17"


@pytest.mark.parametrize("split_index", [False, True], ids=["ordinary-index", "split-index"])
def test_evaluation_spelling_reads_the_archived_index_during_a_live_update(tmp_path, monkeypatch, split_index) -> None:
    from tests.support.worktree_delivery_support import git, make_repo

    workspace = make_repo(tmp_path / "checkout")
    git(workspace, "config", "core.ignorecase", "true")
    rates = workspace / "rates"
    rates.mkdir()
    (rates / "value.txt").write_text("17")
    git(workspace, "add", "rates/value.txt")
    if split_index:
        git(workspace, "update-index", "--split-index")
    oid = git(workspace, "rev-parse", ":rates/value.txt").strip()
    index_path = workspace / ".git" / "index"
    original_index = index_path.read_bytes()
    lstat = Path.lstat
    monkeypatch.setattr(Path, "lstat", lambda path: lstat(rates if path == workspace / "Rates" else path))
    index_paths = snapshot._evaluation_index_paths

    def read_archived_index(*args, **kwargs):
        git(workspace, "update-index", "--force-remove", "rates/value.txt")
        git(workspace, "update-index", "--add", "--cacheinfo", f"100644,{oid},Rates/value.txt")
        return index_paths(*args, **kwargs)

    monkeypatch.setattr(snapshot, "_evaluation_index_paths", read_archived_index)
    program = tmp_path / "candidate.py"
    program.write_text("print(42)\n")
    with io.BytesIO() as data:
        workspace_archive = snapshot._evaluation_workspace_archive(
            data, workspace, program, PurePosixPath(program.name), execution_workspace=PurePosixPath("/workspace"),
            exclude=lambda _path: False,
        )
        assert workspace_archive.index_moves == ()
        with tarfile.open(fileobj=data, mode="r:") as archive:
            saved = archive.extractfile(".git/index")
            assert saved is not None and saved.read() == original_index
    assert "Rates/value.txt" in git(workspace, "ls-files")
    assert index_path.read_bytes() != original_index


@pytest.mark.parametrize(
    "layout", ["worktree", "bare-origin-worktree", "shared-worktree", "shared-checkout",
               "submodule", "linked-parent-submodule"],
)
async def test_sdk_evaluation_workspace_carries_git_data(tmp_path, monkeypatch, layout):
    def git(root, *args):
        return subprocess.check_output(["git", "--no-optional-locks", "-C", root, *args], text=True).strip()

    is_submodule = layout in {"submodule", "linked-parent-submodule"}
    origin = tmp_path / "origin"
    origin.mkdir()
    git(origin, "init", "-q")
    (origin / ".gitignore").write_text(".oc_candidates/\ncandidate.py\n")
    (origin / "notes.txt").write_text("committed\n")
    git(origin, "add", ".")
    git(origin, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.test",
        "-c", "commit.gpgsign=false", "commit", "-qm", "Record the initial report")
    git(origin, "-c", "tag.gpgsign=false", "tag", "v1")
    donor_admin = None
    unrelated = None
    preserved_head = None
    if layout.startswith("shared-"):
        shared = tmp_path / "shared"
        git(origin, "clone", "--shared", "-q", ".", str(shared))
        unrelated_file = tmp_path / "unrelated.txt"
        unrelated_file.write_text("unreferenced in the shared checkout\n")
        unrelated = git(origin, "hash-object", "-w", str(unrelated_file))
        (origin / "notes.txt").write_text("recorded before reset\n")
        git(origin, "add", "notes.txt")
        git(origin, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.test",
            "-c", "commit.gpgsign=false", "commit", "-qm", "Record the prior revision")
        preserved_head = git(origin, "rev-parse", "HEAD")
        donor_admin = origin / ".git"
        origin = shared
    elif layout == "bare-origin-worktree":
        bare_origin = tmp_path / "bare"
        git(origin, "clone", "--bare", "-q", ".", str(bare_origin))
        origin = bare_origin
    if is_submodule:
        parent = tmp_path / "superproject"
        parent.mkdir()
        git(parent, "init", "-q")
        module_path = "dependencies/inventory checkout"
        git(parent, "-c", "protocol.file.allow=always", "submodule", "add",
            "--name", "inventory", str(origin), module_path)
        git(parent, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.test",
            "-c", "commit.gpgsign=false", "commit", "-qm", "Record the inventory submodule")
        if layout == "linked-parent-submodule":
            linked_parent = tmp_path / "superproject worktree"
            git(parent, "worktree", "add", "-q", "--detach", str(linked_parent))
            git(linked_parent, "-c", "protocol.file.allow=always", "submodule", "update", "--init")
            parent = linked_parent
        workspace = parent / module_path
        assert Path(git(workspace, "rev-parse", "--show-superproject-working-tree")).samefile(parent)
    elif layout == "shared-checkout":
        workspace = origin
    else:
        workspace = tmp_path / "linked"
        git(origin, "worktree", "add", "-q", "--detach", str(workspace))
    if is_submodule or layout in {"bare-origin-worktree", "shared-checkout"}:
        git(workspace, "config", "--local", "reports.format", "compact")
    else:
        git(workspace, "config", "extensions.worktreeConfig", "true")
        git(workspace, "config", "--worktree", "reports.format", "compact")
    if preserved_head is not None:
        git(workspace, "update-ref", "ORIG_HEAD", preserved_head)
    notes = workspace / "notes.txt"
    notes.write_text("staged\n")
    git(workspace, "add", "notes.txt")
    notes.write_text("working\n")
    candidate = workspace / "candidate.py"
    candidate.write_text("print('live')\n")
    archive = workspace / ".oc_candidates" / "iter_001.py"
    archive.parent.mkdir()
    archive.write_text("print('archived')\n")

    marker = workspace / ".git"
    original_marker = marker.read_bytes() if marker.is_file() else None
    source_admin = Path(git(workspace, "rev-parse", "--absolute-git-dir"))
    common = Path(git(workspace, "rev-parse", "--path-format=absolute", "--git-common-dir"))
    selection = common / "selection.inc"
    profile = source_admin / "profile.inc"
    profile.write_text("[reports]\n\tprofile = source checkout\n")
    git(workspace, "config", "--file", str(selection), "--add", f"includeIf.gitdir:{source_admin}.path", str(profile))
    git(workspace, "config", "--file", str(common / "config"), "--add", "include.path", "./selection.inc")
    guest = tmp_path / "guest"
    (common / "other.inc").write_text("[reports]\n\tprofile = staging location\n")
    git(workspace, "config", "--file", str(common / "config"), "--add",
        f"includeIf.gitdir:{guest.resolve()}/.git.path", "./other.inc")
    outside = tmp_path / "image-dependency.inc"
    outside.write_text(f'[core]\n\tworktree = "{workspace.resolve()}"\n[reports]\n\tvalue = external-only-fixture\n')
    git(workspace, "config", "--file", str(common / "config"), "--add", "include.path", str(outside))
    image_only = workspace.resolve() / "image-only.inc"
    git(workspace, "config", "--file", str(common / "config"), "--add", "include.path", str(image_only))
    git(workspace, "config", "--file", str(common / "config"), "--add", "include.path", "./late-session.inc")
    original_config = (common / "config").read_bytes()
    index = (source_admin / "index").read_bytes()
    alternates = common / "objects" / "info" / "alternates"
    original_alternates = alternates.read_bytes() if alternates.exists() else None
    commands = (
        ("rev-parse", "HEAD"),
        ("describe", "--tags", "--dirty"),
        ("status", "--porcelain"),
        ("show", ":notes.txt"),
        ("config", "--get", "reports.format"),
        ("config", "--get", "reports.profile"),
    )
    expected = [git(workspace, *command) for command in commands]
    assert expected[1:] == ["v1-dirty", "MM notes.txt", "staged", "compact", "source checkout"]
    guest.mkdir()
    monkeypatch.setattr(evaluation, "DockerEnvironment", FixtureDocker)
    if donor_admin is not None:
        monkeypatch.setenv("GIT_DIR", str(donor_admin))
    async with docker_evaluation_workspace(
        workspace, archive, candidate.name, image="fixture", execution_workspace=str(guest),
    ) as (environment, program):
        if donor_admin is not None:
            monkeypatch.delenv("GIT_DIR")
        # The Docker guest has no access to the source repository's admin directory.
        hidden = tmp_path / "offline-git"
        hidden_donor = tmp_path / "offline-donor"
        common.rename(hidden)
        try:
            if donor_admin is not None:
                donor_admin.rename(hidden_donor)
            assert Path(git(guest, "rev-parse", "--show-toplevel")).samefile(guest)
            assert [git(guest, *command) for command in commands] == expected
            include_paths = git(guest, "config", "--get-all", "include.path").splitlines()
            assert str(outside) in include_paths
            assert str(image_only) in include_paths
            guest_common = Path(git(guest, "rev-parse", "--path-format=absolute", "--git-common-dir"))
            (guest_common / "late-session.inc").write_text("[reports]\n\tlate = private session\n")
            assert git(guest, "config", "--get", "reports.late") == "private session"
            assert not any(
                b"external-only-fixture" in path.read_bytes()
                for path in guest.rglob("*") if not path.is_symlink() and path.is_file()
            )
            if is_submodule:
                assert not git(guest, "rev-parse", "--show-superproject-working-tree")
            if preserved_head is not None:
                assert git(guest, "rev-parse", "ORIG_HEAD") == preserved_head
                assert git(guest, "show", "ORIG_HEAD:notes.txt") == "recorded before reset"
            if unrelated is not None:
                assert not (guest_common / "objects" / "info" / "alternates").exists()
                assert (await environment.exec_cmd(f"git cat-file -e {shlex.quote(unrelated)}")).returncode != 0
            result = await environment.exec_cmd(shlex.join((sys.executable, program)))
            assert result.returncode == 0 and result.stdout == "archived\n"
            (guest / "notes.txt").write_text("new private revision\n")
            git(guest, "add", "notes.txt")
            assert git(guest, "show", ":notes.txt") == "new private revision"
        finally:
            if donor_admin is not None and hidden_donor.exists():
                hidden_donor.rename(donor_admin)
            hidden.rename(common)
    assert (marker.read_bytes() if marker.is_file() else None) == original_marker
    assert (source_admin / "index").read_bytes() == index
    assert (common / "config").read_bytes() == original_config
    assert (alternates.read_bytes() if alternates.exists() else None) == original_alternates
    assert notes.read_text() == "working\n"
    assert candidate.read_text() == "print('live')\n"
    assert git(workspace, "show", ":notes.txt") == "staged"


@pytest.mark.parametrize("linked", [False, True], ids=["checkout", "linked-worktree"])
async def test_sdk_evaluation_workspace_carries_partial_clone_objects(tmp_path, monkeypatch, linked) -> None:
    from tests.support.worktree_delivery_support import git, make_repo

    source = make_repo(tmp_path / "project")
    for name, value in (("visible/rate.txt", "17"), ("hidden/rate.txt", "31")):
        path = source / name
        path.parent.mkdir()
        path.write_text(value)
    git(source, "add", ".")
    git(source, "-c", "commit.gpgsign=false", "commit", "-qm", "Record rates")
    git(source, "-c", "tag.gpgsign=false", "tag", "v1")
    head = git(source, "rev-parse", "HEAD").strip()
    off_cone = git(source, "rev-parse", "HEAD:hidden/rate.txt").strip()
    origin = tmp_path / "origin.git"
    reference = tmp_path / "partial reference"
    workspace = tmp_path / "checkout"
    git(source, "clone", "--bare", "-q", ".", str(origin))
    git(origin, "config", "uploadpack.allowFilter", "true")
    git(source, "clone", "--no-local", "--no-checkout", "--filter=blob:none", "-q", origin.as_uri(), str(reference))
    git(source, "clone", "--no-local", "--sparse", "--filter=blob:none", "--reference", str(reference),
        "-q", origin.as_uri(), str(workspace))
    git(workspace, "sparse-checkout", "set", "--cone", "--sparse-index", "visible")
    if linked:
        linked_workspace = tmp_path / "linked checkout"
        git(workspace, "worktree", "add", "-q", "--detach", "--no-checkout", str(linked_workspace), "HEAD")
        git(linked_workspace, "sparse-checkout", "set", "--cone", "--sparse-index", "visible")
        git(linked_workspace, "reset", "--hard", "HEAD")
        workspace = linked_workspace
    monkeypatch.setenv("GIT_NO_LAZY_FETCH", "1")
    assert git(workspace, "describe", "--tags", "--dirty").strip() == "v1"
    missing = ("rev-list", "--objects", "--no-object-names", "--all", "--missing=print")
    assert f"?{off_cone}" in git(workspace, *missing).splitlines()
    common = Path(git(workspace, "rev-parse", "--path-format=absolute", "--git-common-dir").strip())
    alternate = common / "objects/info/alternates"
    original_pointer = alternate.read_bytes()
    candidate = tmp_path / "archived.py"
    candidate.write_text('from pathlib import Path\nprint(Path("visible/rate.txt").read_text())\n')
    guest = tmp_path / "evaluation"
    guest.mkdir()
    monkeypatch.setattr(evaluation, "DockerEnvironment", FixtureDocker)
    async with docker_evaluation_workspace(
        workspace, candidate, "candidate.py", image="fixture", execution_workspace=str(guest),
    ) as (environment, path):
        offline_reference = reference.rename(tmp_path / "offline reference")
        offline_origin = origin.rename(tmp_path / "offline origin")
        try:
            assert git(guest, "describe", "--tags", "--dirty").strip() == "v1"
            present = git(
                guest, "rev-list", "--objects", "--no-object-names", "--all", "--missing=allow-promisor",
            ).splitlines()
            assert head in present and off_cone not in present
            assert f"?{off_cone}" in git(guest, *missing).splitlines()
            assert not list((guest / ".git").rglob("alternates"))
            result = await environment.exec_cmd(shlex.join((sys.executable, path)))
            assert result.returncode == 0 and result.stdout.strip() == "17"
            assert not (guest / "hidden").exists()
        finally:
            offline_origin.rename(origin)
            offline_reference.rename(reference)
    assert alternate.read_bytes() == original_pointer
    assert f"?{off_cone}" in git(workspace, *missing).splitlines()


@pytest.mark.parametrize("layout", [
    "ordinary", "linked", "split", "nested", "submodule", "separate-git-dir", "separate-git-dir-absolute",
    "separate-git-dir-nested",
])
async def test_sdk_evaluation_workspace_refreshes_private_git_index(tmp_path, monkeypatch, layout) -> None:
    from tests.support.worktree_delivery_support import git, make_repo

    repository = make_repo(tmp_path / "inventory")
    for name, value in (
        ("visible/rate.txt", "17"), ("visible/filtered.txt", "19"),
        ("hidden/clean.txt", "31"), ("hidden/edited.txt", "41"),
    ):
        path = repository / name
        path.parent.mkdir(exist_ok=True)
        path.write_text(value, encoding="utf-8")
    (repository / ".gitattributes").write_text("visible/filtered.txt filter=fixture\n", encoding="utf-8")
    git(repository, "add", ".")
    git(repository, "-c", "commit.gpgsign=false", "commit", "-qm", "Record rates")

    workspace = checkout = repository
    if layout == "linked":
        workspace = checkout = tmp_path / "linked inventory"
        git(repository, "worktree", "add", "--detach", str(checkout))
    if layout == "separate-git-dir-nested":
        workspace = tmp_path / "evaluation root"
        workspace.mkdir()
        checkout = workspace / "nested inventory"
        repository.rename(checkout)
    if layout.startswith("separate-git-dir"):
        git(checkout, "init", "--separate-git-dir", str(workspace / ".vcs"))
        if layout == "separate-git-dir":
            (checkout / ".git").write_text("gitdir: .vcs\n", encoding="utf-8")
    if layout in ("nested", "submodule"):
        workspace = make_repo(tmp_path / "parent")
        checkout = workspace / "regional inventory"
        if layout == "nested":
            git(repository, "clone", str(repository), str(checkout))
        else:
            git(workspace, "-c", "protocol.file.allow=always", "submodule", "add", str(repository), checkout.name)
            git(workspace, "commit", "-qm", "Record the regional inventory")
    edited = checkout / "hidden" / "edited.txt"
    os.utime(edited, (946684800, 946684800))
    git(checkout, "update-index", "--refresh")
    if layout == "split":
        git(checkout, "update-index", "--split-index")
    index = Path(git(checkout, "rev-parse", "--path-format=absolute", "--git-path", "index").strip())
    original_index = index.read_bytes()
    edited.write_text("51", encoding="utf-8")
    os.utime(edited, (946684800, 946684800))

    archive = tmp_path / "archived.py"
    archive.write_text("print(17)\n", encoding="utf-8")
    guest = tmp_path / "private checkout"
    guest.mkdir()
    filter_calls = tmp_path / "filter-called"
    hook_calls = tmp_path / "hook-called"
    git(checkout, "config", "filter.fixture.clean", f"touch {shlex.quote(str(filter_calls))} && cat")
    hook = index.parent / "hooks" / "post-index-change"
    hook.parent.mkdir(exist_ok=True)
    hook.write_text(f"#!/bin/sh\ntouch {shlex.quote(str(hook_calls))}\n", encoding="utf-8")
    hook.chmod(0o755)

    monkeypatch.setattr(evaluation, "DockerEnvironment", FixtureDocker)
    monkeypatch.setenv("GIT_INDEX_FILE", str(index))
    monkeypatch.setenv("GIT_OPTIONAL_LOCKS", "0")
    async with docker_evaluation_workspace(
        workspace, archive, "candidate.py", image="fixture", execution_workspace=str(guest),
    ):
        assert not filter_calls.exists()
        assert not hook_calls.exists()
        monkeypatch.delenv("GIT_INDEX_FILE")
        private = guest / checkout.relative_to(workspace)
        if layout.startswith("separate-git-dir"):
            assert Path(git(private, "rev-parse", "--absolute-git-dir").strip()) == (guest / ".vcs").resolve()
        sparse = subprocess.run(
            [
                "git", "-C", str(private), "-c", "filter.fixture.clean=cat",
                "-c", "core.hooksPath=/dev/null", "sparse-checkout", "set", "--cone", "visible",
            ], check=True, capture_output=True, text=True,
        )
        assert "hidden/clean.txt" not in sparse.stderr
        assert not (private / "hidden" / "clean.txt").exists()
        assert (private / "hidden" / "edited.txt").read_text(encoding="utf-8") == "51"
        assert git(private, "status", "--porcelain", "--untracked-files=no").strip() == "M hidden/edited.txt"
    assert index.read_bytes() == original_index
    assert (checkout / "hidden" / "clean.txt").read_text(encoding="utf-8") == "31"
    assert edited.read_text(encoding="utf-8") == "51"
    assert not (index.parent / "info" / "sparse-checkout").exists()


@pytest.mark.parametrize("fixture", ["directory", "without-guest-git"])
async def test_sdk_evaluation_workspace_keeps_git_refresh_optional(tmp_path, monkeypatch, fixture) -> None:
    from tests.support.worktree_delivery_support import make_repo

    workspace = tmp_path / "source"
    if fixture == "directory":
        workspace.mkdir()
    else:
        make_repo(workspace)
    archive = tmp_path / "archived.py"
    archive.write_text("print(17)\n", encoding="utf-8")
    guest = tmp_path / "private checkout"
    guest.mkdir()
    refresh_calls = []

    class OptionalGitDocker(FixtureDocker):
        async def _docker(self, *args, **kwargs):
            if args[:2] == ("exec", "-i") and args[-2:] == ("sh", "-es"):
                refresh_calls.append(args)
                kwargs["input_bytes"] = b"PATH=''\n" + kwargs["input_bytes"]
            return await super()._docker(*args, **kwargs)

    monkeypatch.setattr(evaluation, "DockerEnvironment", OptionalGitDocker)
    async with docker_evaluation_workspace(
        workspace, archive, "candidate.py", image="fixture", execution_workspace=str(guest),
    ) as (environment, candidate):
        result = await environment.exec_cmd(shlex.join((sys.executable, candidate)))
        assert result.returncode == 0 and result.stdout == "17\n"
    assert len(refresh_calls) == (0 if fixture == "directory" else 1)


async def test_sdk_evaluation_workspace_releases_container_when_git_refresh_times_out(tmp_path, monkeypatch) -> None:
    from tests.support.worktree_delivery_support import make_repo

    workspace = make_repo(tmp_path / "source")
    archive = tmp_path / "archived.py"
    archive.write_text(CORRECT_PROGRAM, encoding="utf-8")
    guest = tmp_path / "private checkout"
    guest.mkdir()
    containers = []

    class TimeoutDocker(FixtureDocker):
        async def _docker(self, *args, **kwargs):
            if args[:2] == ("exec", "-i") and args[-2:] == ("sh", "-es"):
                assert "--user" not in args
                assert kwargs["timeout"] == DOCKER_CONTROL_TIMEOUT_SECONDS
                containers.append(self)
                raise asyncio.TimeoutError
            return await super()._docker(*args, **kwargs)

    monkeypatch.setattr(evaluation, "DockerEnvironment", TimeoutDocker)
    with pytest.raises(asyncio.TimeoutError):
        async with docker_evaluation_workspace(
            workspace, archive, "candidate.py", image="fixture", execution_workspace=str(guest),
        ):
            pytest.fail("A timed-out import must finish cleanup before yielding the workspace")
    container, = containers
    assert container._container_id is None


async def test_cancelled_evaluation_waits_for_archive_writer(tmp_path, monkeypatch) -> None:
    workspace = tmp_path / "checkout"
    workspace.mkdir()
    program = tmp_path / "archived.py"
    program.write_text(CORRECT_PROGRAM)
    target = FixtureDocker(image="fixture", workspace="/workspace")
    reached_writer = threading.Event()
    resume_writer = threading.Event()
    files = []
    build_archive = snapshot._evaluation_workspace_archive

    def paused_archive(file, *args, **kwargs):
        files.append(file)
        reached_writer.set()
        assert resume_writer.wait(5)
        assert not file.closed
        return build_archive(file, *args, **kwargs)

    async def setup(*args, **kwargs):
        pytest.fail("cancelled archive started a container")

    monkeypatch.setattr(snapshot, "_evaluation_workspace_archive", paused_archive)
    monkeypatch.setattr(target, "setup", setup)

    async def evaluate():
        async with snapshot._open_docker_workspace_archive(
            target, workspace, program, PurePosixPath("candidate.py"), exclude=lambda _path: False,
        ):
            pytest.fail("cancelled archive reached evaluation")

    task = asyncio.create_task(evaluate())
    try:
        assert await asyncio.to_thread(reached_writer.wait, 5)
        task.cancel("archive cancelled")
        await asyncio.sleep(0)
        assert not files[0].closed
    finally:
        resume_writer.set()
        if not reached_writer.is_set():
            task.cancel()
        outcome, = await asyncio.gather(task, return_exceptions=True)
    assert isinstance(outcome, asyncio.CancelledError)
    assert files[0].closed


async def test_reconstruction_runner_keeps_live_path_for_unrelated_links(tmp_path) -> None:
    program = tmp_path / CANDIDATE_FILE
    program.write_text(CORRECT_PROGRAM)
    (tmp_path / "unrelated").symlink_to(tmp_path.with_name(f"{tmp_path.name}-other"))

    def new_environment(_image):
        pytest.fail("unrelated link selected the snapshot evaluator")

    runner = DockerCandidateRunner(ShellEnvironment(), tmp_path, str(tmp_path), sys.executable)
    evaluator = runner.for_reconstruction(CANDIDATE_FILE, new_environment)
    assert await evaluator.run(program, "solve", [[1, -2]]) == [{"ok": True, "output": 3}]

    # Archive handoffs still need the ordinary projection for a relative checkout.
    archive_dir = tmp_path / ".oc_candidates" / "evaluation-copy"
    archive_dir.mkdir(parents=True)
    (tmp_path / "local-data.txt").write_text("17", encoding="utf-8")
    archived = archive_dir / CANDIDATE_FILE
    archived.write_text('''from pathlib import Path

root = Path(__file__).resolve().parent
assert not (root / ".oc_candidates").exists()

def solve(value):
    return value + int((root / "local-data.txt").read_text())
''', encoding="utf-8")
    assert await evaluator.run_archive(archived, "solve", [3]) == [{"ok": True, "output": 20}]


@pytest.mark.parametrize("mounted", [False, True], ids=["running", "live-workspace"])
async def test_reconstruction_runner_rejects_a_borrowed_container_without_cleaning_it(tmp_path, mounted) -> None:
    workspace = tmp_path / "source"
    workspace.mkdir()
    program = workspace / CANDIDATE_FILE
    program.write_text(CORRECT_PROGRAM)
    container_workspace = tmp_path / "container"
    container_workspace.mkdir()
    (workspace / "absolute").symlink_to(container_workspace / "rates")
    borrowed = FixtureDocker(image="fixture", workspace=str(container_workspace))
    initial_id = await borrowed.setup()
    if mounted:
        borrowed.host_workspace = str(workspace)
    live = borrowed if mounted else FixtureDocker(image="fixture", workspace=str(container_workspace))
    if not mounted:
        await live.setup()
    runner = DockerCandidateRunner(live, workspace, str(container_workspace), sys.executable)

    def new_environment(image):
        borrowed._image = image
        return borrowed

    evaluator = runner.for_reconstruction(CANDIDATE_FILE, new_environment)

    with pytest.raises(ValueError, match="owned Docker container"):
        await evaluator.run(program, "solve", [[1]])
    assert borrowed._container_id == initial_id
    assert not live.snapshots


def test_container_runner_registers_candidate_for_dataclass_annotations(tmp_path: Path) -> None:
    program = tmp_path / CANDIDATE_FILE
    program.write_text(
        """from __future__ import annotations
import sys
from dataclasses import dataclass

@dataclass
class PrefixState:
    total: int = 0

def solve(xs):
    assert sys.flags.isolated
    assert sys.modules[__name__].__dict__ is globals()
    assert sys.modules[__name__].__spec__.origin == __file__
    state = PrefixState()
    outputs = []
    for x in xs:
        state.total += x
        outputs.append(state.total)
    return outputs
""",
        encoding="utf-8",
    )
    runner = DockerCandidateRunner(ShellEnvironment(), tmp_path, str(tmp_path), sys.executable)

    assert asyncio.run(runner.run(program, "solve", [[1, -2], [4], []])) == [
        {"ok": True, "output": [1, -1]},
        {"ok": True, "output": [4]},
        {"ok": True, "output": []},
    ]


def test_container_runner_uses_current_source_with_existing_bytecode(tmp_path: Path) -> None:
    program = tmp_path / CANDIDATE_FILE
    prefix = "import math, sys\nassert sys.flags.isolated\nassert __spec__.origin == __file__\n"
    stale = prefix + "def solve(xs):\n    return math.prod(xs)\n"
    current = prefix + "def solve(xs):\n    return math.fsum(xs)\n"
    assert len(stale) == len(current)
    program.write_text(stale, encoding="utf-8")
    timestamp = program.stat().st_mtime_ns
    py_compile.compile(str(program), doraise=True)
    program.write_text(current, encoding="utf-8")
    os.utime(program, ns=(timestamp, timestamp))
    runner = DockerCandidateRunner(ShellEnvironment(), tmp_path, str(tmp_path), sys.executable)

    assert asyncio.run(runner.run(program, "solve", [[2, 3]])) == [{"ok": True, "output": 5.0}]
    assert len(list(tmp_path.glob("__pycache__/*.pyc"))) == 1


def test_final_selection_scores_the_selected_source_after_same_second_rewrite(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import shutil

    main = _load_main()
    task = fake_task()
    runner = DockerCandidateRunner(ShellEnvironment(), tmp_path, str(tmp_path), sys.executable)
    program = tmp_path / CANDIDATE_FILE
    timestamp = 1_700_000_000_000_000_000

    class RewritingContext(ScriptedContext):
        code_turn = 0

        async def agent(self, prompt: str, *, schema: dict | None = None, **kwargs: Any):
            if schema is not None:
                return await super().agent(prompt, schema=schema, **kwargs)
            self.code_turn += 1
            operator = "sum" if self.code_turn == 1 else "max"
            program.write_text(f"def solve(xs):\n    return {operator}(abs(x) for x in xs)\n", encoding="utf-8")
            written = timestamp - 2_000_000_000 if self.code_turn == 1 else timestamp
            os.utime(program, ns=(written, written))
            return "done"

    copy = shutil.copy

    def copy_in_final_second(source: Any, destination: Any, *args: Any, **kwargs: Any):
        result = copy(source, destination, *args, **kwargs)
        if Path(destination) == program:
            os.utime(program, ns=(timestamp, timestamp))
        return result

    monkeypatch.setattr(shutil, "copy", copy_in_final_second)
    binding = main.make_reconstruction_task(task, tmp_path, runner, [], QueryLog())
    out = asyncio.run(reconstruct(RewritingContext(tmp_path), {"task": binding, "max_iterations": 2}))
    score = asyncio.run(main.score_held_out(task, program, runner))

    assert out["final_program"] == "iter_001.py"
    assert program.read_text(encoding="utf-8") == CORRECT_PROGRAM
    assert score == {"passed": 2, "total": 2, "solved": True, "failures": []}


def _empty_proposer_record() -> dict[str, Any]:
    return {
        "task": "Sum_Abs",
        "mode": "paper-active",
        "status": "completed",
        "solved": False,
        "tokens": 0,
        "queries": 0,
        "candidate": None,
        "held_out_failures": [f"{CANDIDATE_FILE} missing"],
        "workflow": {
            "stop_reason": "proposer_failed",
            "iterations": 0,
            "known_examples": 0,
            "final_program": None,
            "final_score": None,
            "examples": [],
            "candidate_exists": False,
        },
    }


@pytest.mark.parametrize("failures", [None, [{"exception_type": "RuntimeError", "label": "propose:0.1"}]])
def test_resume_retries_empty_failed_provider_records(failures: list[dict[str, Any]] | None) -> None:
    main = _load_main()
    record = _empty_proposer_record()
    if failures is not None:
        record["agent_failures"] = failures
    assert main.is_finished(record) is False


@pytest.mark.parametrize(
    "changes,workflow_changes",
    [
        ({"agent_failures": []}, {}),
        ({"candidate": CORRECT_PROGRAM}, {}),
        ({"tokens": 1}, {}),
        ({"tokens": None}, {}),
        ({}, {"candidate_exists": True}),
        ({}, {"stop_reason": "early_stop"}),
        ({}, {"iterations": 1}),
        ({}, {"known_examples": 2}),
        ({}, {"rounds": [{"reply": "done"}]}),
        ({"agent_failures": [{"exception_type": "RuntimeError"}]}, {"rounds": [{"reply": "done"}]}),
        (
            {"agent_failures": [{"exception_type": "RuntimeError"}]},
            {"examples": [[[1], 1, "agent"]]},
        ),
    ],
)
def test_resume_keeps_zero_token_results_with_successful_output(
    changes: dict[str, Any], workflow_changes: dict[str, Any]
) -> None:
    main = _load_main()
    record = _empty_proposer_record()
    record.update(changes)
    record["workflow"].update(workflow_changes)
    assert main.is_finished(record) is True


@pytest.mark.parametrize("legacy,failed_tokens", [(False, 0), (False, 37), (True, 0)],
                         ids=["current-record", "billed-failure", "legacy-record"])
@pytest.mark.parametrize("write_candidate", [True, False], ids=["zero-usage-candidate", "zero-usage-reply"])
def test_failed_provider_batch_persists_retryable_task_and_resume_runs_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, legacy: bool, failed_tokens: int, write_candidate: bool
) -> None:
    from opencollab import OpenCollab
    from opencollab.adapters._env_local import LocalEnvironment
    from opencollab.adapters.llm.types import LLMResponse, Usage

    main = _load_main()
    billed_tokens = []

    class FailingLLM:
        async def complete(self, messages: Any, tools: Any = None, temperature: float = 0.0, **kwargs: Any):
            billed_tokens.append(failed_tokens)
            failure = RuntimeError("controlled provider failure")
            if failed_tokens:
                failure.usage = Usage(input_tokens=10, output_tokens=failed_tokens - 10)
            raise failure

    class WritingLLM:
        calls = 0

        async def complete(self, messages: Any, **kwargs: Any):
            self.calls += 1
            if self.calls == 1 and write_candidate:
                return LLMResponse(
                    tool_calls=[
                        {
                            "id": "write-candidate",
                            "type": "function",
                            "function": {
                                "name": "file_write",
                                "arguments": json.dumps(
                                    {"path": CANDIDATE_FILE, "mode": "create", "content": CORRECT_PROGRAM}
                                ),
                            },
                        }
                    ],
                    finish_reason="tool_calls",
                )
            return LLMResponse(content="done", finish_reason="stop")

    llm_type = FailingLLM

    class OfflineClient(OpenCollab):
        def __init__(self, workspace: Any, *, environment: Any = None):
            super().__init__(
                workspace,
                model="offline-model",
                provider="openai",
                api_key="offline",  # pragma: allowlist secret
                base_url="https://offline.invalid/v1",
                config={"wire_protocol": "chat_completions"},
                environment=environment,
            )

        async def workflow(self, *args: Any, **kwargs: Any):
            return await super().workflow(*args, **kwargs, llm=llm_type(), limit_mode="explicit")

    class OfflineEnvironment:
        async def setup(self, mount_dir: str | None = None):
            self.local = LocalEnvironment(mount_dir)
            return self.local.workspace

        def __getattr__(self, name: str):
            return getattr(self.local, name)

    monkeypatch.setattr(main, "OpenCollab", OfflineClient)
    monkeypatch.setattr(main, "docker_environment", lambda image: OfflineEnvironment())
    monkeypatch.setattr(main, "load_task", lambda name: fake_task())
    monkeypatch.setattr(main, "set_io2code_root", lambda path: None)
    monkeypatch.setattr(
        main,
        "DockerCandidateRunner",
        lambda environment, workspace: DockerCandidateRunner(
            ShellEnvironment(), workspace, str(workspace), sys.executable
        ),
    )
    argv = ["main.py", "Sum_Abs", "Next_Task", "--runs", str(tmp_path), "--run-name", "retry"]
    monkeypatch.setattr(sys, "argv", argv)

    assert asyncio.run(main.main()) == 1
    run_dir = tmp_path / "retry"
    failed = json.loads((run_dir / "Sum_Abs" / "result.json").read_text(encoding="utf-8"))
    skipped = json.loads((run_dir / "Next_Task" / "result.json").read_text(encoding="utf-8"))
    assert failed["status"] == "infrastructure_error"
    assert failed["tokens"] == sum(billed_tokens) and failed["candidate"] is None
    assert failed["agent_failures"] and failed["reason"]
    assert skipped["status"] == "skipped"
    if legacy:
        failed["status"] = "completed"
        failed["reason"] = None
        failed.pop("agent_failures")
        main.persist_record(run_dir, failed)

    retried = []
    original_run_task = main.run_task
    llm_type = WritingLLM

    async def repaired_run_task(name: str, destination: Path, **kwargs: Any):
        retried.append(name)
        return await original_run_task(name, destination, **kwargs)

    monkeypatch.setattr(main, "run_task", repaired_run_task)
    monkeypatch.setattr(sys, "argv", [*argv, "--resume", "--mode", "fixed"])
    assert asyncio.run(main.main()) == 0
    assert retried == ["Sum_Abs", "Next_Task"]
    summary = json.loads((run_dir / "summary.json").read_text(encoding="utf-8"))
    assert len(summary) == 2 and all(record["solved"] == write_candidate for record in summary)
    assert all(record["tokens"] == 0 and record["agent_failures"] == [] for record in summary)
    assert all(record["status"] == "completed" for record in summary)

    assert asyncio.run(main.main()) == 0
    assert retried == ["Sum_Abs", "Next_Task"]
