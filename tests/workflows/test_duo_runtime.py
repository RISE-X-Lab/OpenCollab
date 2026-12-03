"""Duo executes real local tools, isolated candidates, tests, and adoption."""

from __future__ import annotations

import asyncio
import copy
import json
import logging
import os
import shlex
import subprocess
import sys
from contextlib import nullcontext
from pathlib import Path

import pytest

from opencollab import OpenCollab
from opencollab.adapters.docker_isolation import DockerIsolationPool, _DockerOwner
from opencollab.adapters.env import LocalEnvironment
from opencollab.adapters.llm.types import LLMResponse, Usage
from opencollab.adapters.worktree_pool import WorktreePool
from opencollab.bootstrap import _workflow_runtime_session as workflow_session
from opencollab.bootstrap.single2_prompt import SINGLE2_SYSTEM_PROMPT
from opencollab.bootstrap.workflow_runtime import run_workflow
from opencollab.builtin_workflows import duo
from opencollab.builtin_workflows.duo import _candidate_records, _dual_coder, _file_selection
from opencollab.environments import DockerOptions, docker_isolation_provider
from opencollab.sdk.result import RunError
from tests.support.duo_sandbox_test_support import simulate_candidate_sandbox


def _git(path, *args):
    return subprocess.run(
        ["git", "-C", str(path), *args], capture_output=True, text=True, check=True,
    ).stdout

def _repository(path, *, both_pass):
    path.mkdir()
    _git(path, "init", "-q")
    _git(path, "config", "user.name", "Test")
    _git(path, "config", "user.email", "test@example.invalid")
    (path / "source.py").write_text("def value():\n    return 1\n", encoding="utf-8")
    comparison = ">= 2" if both_pass else "== 3"
    (path / "test_public.py").write_text(
        "from source import value\n\ndef test_public():\n"
        f"    assert value() {comparison}\n",
        encoding="utf-8",
    )
    (path / ".gitignore").write_text("__pycache__/\n.pytest_cache/\n", encoding="utf-8")
    _git(path, "add", ".")
    _git(path, "commit", "-qm", "\u521d\u59cb\u6d4b\u8bd5\u4ed3\u5e93")
    return path

def _tool_response(name, arguments, sequence):
    return LLMResponse(
        content=None,
        tool_calls=[{
            "id": f"call-{sequence}", "type": "function",
            "function": {"name": name, "arguments": json.dumps(arguments)},
        }],
        finish_reason="tool_calls", usage=Usage(5, 3),
    )

def _last_tool_result(messages):
    return next(message["content"] for message in reversed(messages) if message["role"] == "tool")


@pytest.mark.parametrize("shell_opt_in", [None, False, True])
@pytest.mark.parametrize("parent_process_isolated", [False, True])
async def test_duo_worktree_candidates_keep_file_tools_and_exclude_bash(
    tmp_path, monkeypatch, caplog, shell_opt_in, parent_process_isolated,
):
    # A shared container can be isolated from the host while sharing the source namespace.
    monkeypatch.setattr(LocalEnvironment, "process_isolated", parent_process_isolated)
    repo = _repository(tmp_path / "repo", both_pass=False)

    class Solver:
        calls = 0

        def context_window(self):
            return 1_048_576

        async def complete(self, messages, tools=None, **kwargs):
            self.calls += 1
            names = {tool["function"]["name"] for tool in tools}
            assert "bash" not in names
            assert {"file_read", "file_write", "apply_patch", "grep", "git_diff"} <= names
            if self.calls % 2:
                return _tool_response("file_write", {
                    "path": "source.py", "mode": "create", "overwrite": True,
                    "content": "def value():\n    return 3\n",
                }, self.calls)
            return LLMResponse(content="Candidate ready", usage=Usage(5, 3))

    solver = Solver()
    args = {"goal": "Return 3"}
    if shell_opt_in is not None:
        args["allow_unisolated_shell"] = shell_opt_in
    result = await OpenCollab(repo, model="scripted-local-model").workflow(
        "duo", args,
        llm=solver, budget=100_000, max_steps=5, trace=False,
    )
    assert result.ok, result.reason
    assert result.agent_failures == ()
    assert solver.calls == 4
    assert result.output["selection_reason"] == "identical-diff"
    assert result.output["adopted"] == "B"
    assert (repo / "source.py").read_text() == "def value():\n    return 3\n"
    shell_warnings = [
        record.getMessage() for record in caplog.records
        if record.levelno == logging.WARNING and "allow_unisolated_shell" in record.getMessage()
    ]
    if shell_opt_in:
        assert len(shell_warnings) == 1
        assert "docker-session" in shell_warnings[0]
    else:
        assert shell_warnings == []


class _ScriptedCoder:
    def __init__(self, role, command, source):
        self.role = role
        self.command = command
        self.source = source
        self.calls = []

    def context_window(self):
        return 1_048_576

    async def complete(self, messages, tools=None, **kwargs):
        self.calls.append(copy.deepcopy(messages))
        assert self.source.read_text() == "def value():\n    return 1\n"
        step = len(self.calls)
        if step == 1:
            return _tool_response("file_read", {"path": "source.py"}, step)
        if step == 2:
            assert "return 1" in _last_tool_result(messages)
            content = "def value():\n    return " + ("2" if self.role == "A" else "3") + "\n"
            return _tool_response("file_write", {"path": "source.py", "mode": "create", "content": content}, step)
        if step == 3:
            return _tool_response("bash", {"command": self.command}, step)
        return LLMResponse(content=f"Candidate {self.role} finished", usage=Usage(5, 3))

class _ScriptedJudge:
    def __init__(self, *, file_evidence):
        self.file_evidence = file_evidence
        self.calls = []

    def context_window(self):
        return 1_048_576

    async def complete(self, messages, tools=None, **kwargs):
        self.calls.append(copy.deepcopy(messages))
        step = len(self.calls)
        if not tools:
            return LLMResponse(content="Role context received", usage=Usage(5, 3))
        if self.file_evidence and step <= 2:
            role = "A" if step == 1 else "B"
            return _tool_response("read_candidate_evidence", {"path": f"{role}/candidate.diff"}, step)
        return _tool_response("structured_output", {
            "winner": "B", "requirements_complete": True,
            "requirements": [{
                "requirement": "value() must return 3",
                "a_coverage": "not_covered", "b_coverage": "covered",
                "a_evidence": ["source.py changes value() to return 2"],
                "b_evidence": ["source.py changes value() to return 3"],
            }],
            "rationale": "The source.py diff for B returns the required value 3",
        }, step)

def _script_sessions(monkeypatch, source, command):
    sessions = []
    original = workflow_session.build_session

    def build(**kwargs):
        names = [tool.name for tool in kwargs["agent"].tools]
        if "bash" in names:
            role = "A" if not sessions else "B"
            llm = _ScriptedCoder(role, command, source)
        else:
            llm = _ScriptedJudge(file_evidence="read_candidate_evidence" in names)
        session = original(**kwargs, llm=llm)
        sessions.append((session, kwargs, llm))
        return session

    monkeypatch.setattr(workflow_session, "build_session", build)
    return sessions


@pytest.mark.parametrize("cleanup_failures", [0, 1, 2])
async def test_duo_docker_session_owns_candidate_leases_until_cleanup(tmp_path, monkeypatch, cleanup_failures):
    repo = _repository(tmp_path / "repo", both_pass=False)
    (repo / "notes.txt").write_text("User work\n")
    command = f"{shlex.quote(sys.executable)} -m pytest -q -rA -p no:cacheprovider test_public.py"
    sessions = _script_sessions(monkeypatch, repo / "source.py", command)
    monkeypatch.setattr(LocalEnvironment, "process_isolated", True)
    sandbox_pools = []
    worktree_pools = []

    class CandidatePool(WorktreePool):
        release_attempts = 0

        async def release_env(self, env):
            self.release_attempts += 1
            if self is worktree_pools[0] and self.release_attempts <= cleanup_failures:
                raise OSError("injected candidate cleanup failure")
            await super().release_env(env)

    async def create_owner(pool, _role, source):
        workspace = tmp_path / f"fixture-{len(sandbox_pools)}"
        workspace.mkdir()
        container = LocalEnvironment(str(workspace))
        worktrees = CandidatePool(
            str(repo), use_worktrees=True, base_environment=source, enable_adoption=True,
        )
        owner = _DockerOwner(container, [], worktrees)
        pool._owners.append(owner)
        sandbox_pools.append(pool)
        worktree_pools.append(worktrees)
        return owner

    monkeypatch.setattr(DockerIsolationPool, "_create_owner", create_owner)
    try:
        expected = (
            pytest.raises(RunError, match="workflow runtime failed without finalized execution evidence")
            if cleanup_failures == 2 else nullcontext()
        )
        with expected:
            result = await OpenCollab(
                repo, model="scripted-local-model",
                environment_providers={"docker-session": docker_isolation_provider(scope="session")},
            ).workflow(
                "duo", {"goal": "value() must return 3"}, isolation="docker-session",
                budget=100_000, max_steps=8, trace=False,
            )

        assert len(sessions) == len(sandbox_pools) == 2
        assert worktree_pools[0].release_attempts == (2 if cleanup_failures else 1)
        workspaces = [Path(options["env"].workspace) for _, options, _ in sessions]
        assert len(set(workspaces)) == 2
        assert not workspaces[1].exists()
        assert workspaces[0].exists() is (cleanup_failures == 2)
        assert (repo / "notes.txt").read_text() == "User work\n"
        assert (repo / "source.py").read_text() == "def value():\n    return 3\n"
        if cleanup_failures < 2:
            assert result.metrics["cleanup_quiesced"] is True
            assert result.ok, result.reason
            assert result.output["adopted"] == "B"
            assert result.output["selection_reason"] == "same-command-public-red"
    finally:
        for pool in sandbox_pools:
            await pool.release()


async def test_custom_docker_session_provider_keeps_existing_candidate_workspace(tmp_path, monkeypatch):
    repo = _repository(tmp_path / "repo", both_pass=False)
    seen = []
    original = workflow_session.build_session

    def build(**kwargs):
        seen.append(kwargs["env"])
        return original(**kwargs, llm=_ScriptedJudge(file_evidence=False))

    monkeypatch.setattr(workflow_session, "build_session", build)

    def provider(**options):
        return WorktreePool(use_worktrees=True, **options)

    async def workflow(ctx, _inputs):
        plain = await ctx.agent("Inspect the task", tools=[])
        candidate = await ctx.candidate_agent("Inspect the task", tools=[], label="inspect")
        return {"plain": plain, "candidate": candidate.output}

    result = await OpenCollab(
        repo, model="scripted-local-model", environment_providers={"docker-session": provider},
    ).workflow(workflow, isolation="docker-session", budget=100_000, max_steps=8, trace=False)

    assert result.ok, result.reason
    assert result.output == {"plain": "Role context received", "candidate": "Role context received"}
    assert len(seen) == 2
    assert seen[0].workspace != seen[1].workspace
    assert all(not Path(env.workspace).exists() for env in seen)


async def test_duo_docker_session_delivers_and_removes_real_candidates(tmp_path, monkeypatch):
    image = os.environ.get("OPENCOLLAB_DOCKER_TEST_IMAGE")
    if not image:
        pytest.skip("OPENCOLLAB_DOCKER_TEST_IMAGE selects a local image with Bash, Git and Python")
    repo = _repository(tmp_path / "repo", both_pass=False)
    (repo / "notes.txt").write_text("User work\n")
    command = "python -B -c 'from source import value; print(value())'"
    sessions = _script_sessions(monkeypatch, repo / "source.py", command)
    result = await OpenCollab(
        repo, model="scripted-local-model", environment_providers={
            "docker-session": docker_isolation_provider(DockerOptions(image=image), scope="session"),
        },
    ).workflow(
        "duo", {"goal": "value() must return 3"}, isolation="docker-session",
        budget=100_000, max_steps=8, trace=False, cleanup_timeout=30,
    )

    assert result.ok, result.reason
    assert result.metrics["cleanup_quiesced"] is True
    assert result.output["adopted"] == "B"
    assert len(sessions) == 3
    containers = [options["env"].container_reference for _, options, _ in sessions]
    assert all(len(container) == 64 for container in containers)
    assert len(set(containers)) == 3
    for expected, (_, _, solver) in zip((2, 3), sessions[:2], strict=True):
        assert f"stdout:\n{expected}" in _last_tool_result(solver.calls[-1])
    remaining = subprocess.check_output(
        ["docker", "container", "ls", "-aq", "--no-trunc"], text=True,
    ).splitlines()
    assert not set(containers).intersection(remaining)
    assert (repo / "notes.txt").read_text() == "User work\n"
    assert (repo / "source.py").read_text() == "def value():\n    return 3\n"


@pytest.mark.parametrize("profile", [None, "single2"])
@pytest.mark.parametrize("flow_name,both_pass", [("duo", False), ("duo", True)])
@pytest.mark.parametrize("file_evidence", [False, True])
async def test_duo_named_sdk_executes_candidates_and_adopts_verified_patch(
    tmp_path, monkeypatch, profile, flow_name, both_pass, file_evidence,
):
    simulate_candidate_sandbox(monkeypatch)
    monkeypatch.delenv("OPENCOLLAB_WORKFLOWS_DIR", raising=False)
    monkeypatch.delenv("OPENCOLLAB_UNBOUNDED_LIMITS", raising=False)
    if file_evidence:
        monkeypatch.setattr(_file_selection, "_INLINE_EVIDENCE_MAX_BYTES", 0)
    repo = _repository(tmp_path / "repo", both_pass=both_pass)
    command = f"{shlex.quote(sys.executable)} -m pytest -q -rA -p no:cacheprovider test_public.py"
    sessions = _script_sessions(monkeypatch, repo / "source.py", command)
    evidence = tmp_path / "evidence"
    result = await OpenCollab(repo, model="scripted-local-model", provider="openai").workflow(
        flow_name,
        {"goal": "value() must return 3", "candidate_evidence_dir": str(evidence), "allow_unisolated_shell": True},
        agent_profile=profile, budget=10_000, max_steps=8, trace=False,
    )

    assert result.ok, result.error
    assert result.output["status"] == "done", (result.output, result.agent_failures)
    assert result.output["prompt_revision"] == 8
    assert result.output["winner"] == result.output["adopted"] == "B"
    assert result.output["shared_public_command"] == command
    assert result.output["judge_used"] is both_pass
    assert result.output["selection_reason"] == ("contract-adjudicated" if both_pass else "same-command-public-red")
    for role in ("A", "B"):
        candidate = result.output["candidates"][role]
        assert candidate["changed_paths"] == ["source.py"]
        assert candidate["public_command"] == command
        records = candidate["public_test_records"]
        assert len(records) == 1
        assert records[0]["target"] == "test_public.py"
        assert records[0]["command"] == command
        green = role == "B" or both_pass
        assert records[0]["verified"] is green
        assert records[0]["exit_code"] == (0 if green else 1)
    assert (repo / "source.py").read_text() == "def value():\n    return 3\n"
    assert _git(repo, "diff", "--name-only").splitlines() == ["source.py"]
    assert result.metrics["sessions"] == (3 if both_pass else 2)
    coder_workspaces = [Path(kwargs["env"].workspace) for _, kwargs, _ in sessions[:2]]
    assert len(set(coder_workspaces)) == 2
    assert all(workspace != repo and not workspace.exists() for workspace in coder_workspaces)
    assert "return 1" in _last_tool_result(sessions[1][2].calls[1])
    assert command in str(sessions[1][2].calls[0])
    for session, kwargs, scripted in sessions:
        assert "final deliverable" in str(scripted.calls[0])
        assert "affected focused checks" in str(scripted.calls[0])
        actual_profile = kwargs["agent_profile"]
        assert (None if actual_profile is None else actual_profile.name) == profile
        if profile == "single2":
            assert session.agent.system_prompt.startswith(SINGLE2_SYSTEM_PROMPT)
            assert "They take precedence over the general software-repair duties" in session.agent.system_prompt
            assert "following the runtime's permissions and delivery requirements" in scripted.calls[0][0]["content"]
            assert "Do not alter protected validation" in scripted.calls[0][0]["content"]
    if both_pass:
        judge, _, scripted = sessions[2]
        names = [tool.name for tool in judge.agent.tools]
        if file_evidence:
            assert set(names) == {"read_candidate_evidence", "structured_output"}
            assert len(scripted.calls) == 3
            assert "return 2" in _last_tool_result(scripted.calls[1])
            assert "return 3" in _last_tool_result(scripted.calls[2])
        else:
            assert names == ["structured_output"]
            assert len(scripted.calls) == 1
            prompt = next(message["content"] for message in scripted.calls[0]
                          if "\nCandidate evidence\n" in message.get("content", ""))
            payload, _ = json.JSONDecoder().raw_decode(prompt.split("\nCandidate evidence\n", 1)[1])
            for role, value in [("A", "2"), ("B", "3")]:
                inline = payload["inline_comparison"][role]
                assert f"return {value}" in inline["diff"]
                assert inline["candidate_report"] == f"Candidate {role} finished"
                assert inline["public_test_records"] == result.output["candidates"][role]["public_test_records"]
                assert inline["report_is_model_supplied"] is True
        directories = list(evidence.glob("duo-evidence-*"))
        assert len(directories) == 1
        assert "return 3" in (directories[0] / "B/candidate.diff").read_text()
    completed = subprocess.run(shlex.split(command), cwd=repo, capture_output=True, text=True)
    assert completed.returncode == 0, completed.stdout + completed.stderr
    assert "1 passed" in completed.stdout

@pytest.mark.parametrize(("outcome", "exit_code", "issue_field"), [
    ("timeout", -1, "timed_out"),
    ("missing-executable", 127, "failure_unconfirmed"),
    ("missing-module", 1, "failure_unconfirmed"),
    ("missing-plugin", 1, "failure_unconfirmed"),
    ("failed-assertion", 1, None),
    ("quiet-assertion", 1, None),
    ("quiet-classic", 1, None),
    ("quiet-verbose-items", 1, None),
    ("quiet-fail-fast", 1, None),
])
async def test_duo_distinguishes_incomplete_public_test_runs_from_failures(
    tmp_path, monkeypatch, outcome, exit_code, issue_field,
):
    simulate_candidate_sandbox(monkeypatch)
    repo = _repository(tmp_path / "repo", both_pass=True)
    if outcome == "timeout":
        (repo / "test_public.py").write_text(
            "from time import sleep\nfrom source import value\n\n"
            "def test_public():\n    sleep(1.25)\n    assert value() >= 2\n",
            encoding="utf-8",
        )
    if outcome in {"quiet-classic", "quiet-fail-fast"}:
        test_file = repo / "test_public.py"
        with test_file.open("a", encoding="utf-8") as tests:
            tests.write("\ndef test_second():\n    assert value() >= 2\n")
    ignore = repo / ".gitignore"
    ignore.write_text(ignore.read_text() + ".venv\nlocal_pytest_plugin.py\npytest.ini\n", encoding="utf-8")
    _git(repo, "add", "test_public.py", ".gitignore")
    _git(repo, "commit", "-qm", "Configure the public test fixture")
    python = shlex.quote(sys.executable)
    runner = {
        "missing-executable": ".venv/bin/pytest",
        "missing-module": ".venv/bin/python -m pytest",
        "missing-plugin": ".venv/bin/python -m pytest -p local_pytest_plugin",
    }.get(outcome, f"{python} -m pytest")
    available_venv = shlex.quote(str(Path(sys.executable).parent.parent))
    command = f"{runner} -q -rA -p no:cacheprovider test_public.py"
    if outcome == "quiet-fail-fast":
        command += " -x"
    setup = {}
    if outcome.startswith("missing-"):
        setup = {"A": f"ln -s {available_venv} .venv", "B": f"{python} -m venv --without-pip .venv"}
    if outcome == "missing-plugin":
        setup["B"] = setup["A"]
        setup["A"] += " && touch local_pytest_plugin.py"
    if outcome.startswith("quiet-"):
        config = "[pytest]\naddopts = -q --no-summary\n"
        if outcome == "quiet-classic":
            config += "console_output_style = classic\n"
        if outcome == "quiet-verbose-items":
            config += "verbosity_test_cases = 1\n"
        setup["B"] = f"printf %s {shlex.quote(config)} > pytest.ini"
    judge = _ScriptedJudge(file_evidence=False)
    values = {"A": 2, "B": 3} if issue_field else {"A": 3, "B": 0}

    class Solver:
        def context_window(self):
            return judge.context_window()

        async def complete(self, messages, tools=None, **kwargs):
            prompt = next(message["content"] for message in messages if message["role"] == "user")
            role = next((role for role in values if f"You are candidate {role}" in prompt), None)
            if role is None:
                return await judge.complete(messages, tools, **kwargs)
            step = sum(message["role"] == "tool" for message in messages)
            if step == 0:
                return _tool_response("file_write", {
                    "path": "source.py", "mode": "create", "overwrite": True,
                    "content": f"def value():\n    return {values[role]}\n",
                }, step)
            if role in setup and step == 1:
                return _tool_response("bash", {"command": setup[role]}, step)
            if step == (2 if role in setup else 1):
                timeout = 1 if outcome == "timeout" and role == "B" else 30
                return _tool_response("bash", {"command": command, "timeout": timeout}, step)
            return LLMResponse(content=f"Candidate {role} finished", usage=Usage(5, 3))

    result = await OpenCollab(repo, model="scripted-local-model").workflow(
        "duo", {"goal": "value() must return 3"},
        llm=Solver(), budget=100_000, max_steps=5, trace=False, limit_mode="explicit",
    )

    assert result.ok, result.reason
    assert (repo / "source.py").read_text() == "def value():\n    return 3\n"
    if outcome in {"quiet-classic", "quiet-fail-fast"}:
        completed = subprocess.run(shlex.split(command), cwd=repo, capture_output=True, text=True)
        assert completed.returncode == 0, completed.stdout + completed.stderr
        assert "2 passed" in completed.stdout
    passing, = result.output["candidates"]["A"]["public_test_records"]
    assert (passing["exit_code"], passing["verified"]) == (0, True)
    record, = result.output["candidates"]["B"]["public_test_records"]
    assert (record["exit_code"], record["verified"]) == (exit_code, False)
    if issue_field:
        assert result.output["adopted"] == "B"
        assert result.output["selection_reason"] == "contract-adjudicated"
        assert record[issue_field] is True
        messages, = judge.calls
        prompt = next(message["content"] for message in messages if "\nCandidate evidence\n" in message["content"])
        payload, _ = json.JSONDecoder().raw_decode(prompt.split("\nCandidate evidence\n", 1)[1])
        shared, = payload["inline_comparison"]["shared_public_test_records"]
        assert shared["B"][issue_field] is True
    else:
        assert result.output["adopted"] == "A"
        assert result.output["selection_reason"] == "same-command-public-red"
        assert "timed_out" not in record
        assert "failure_unconfirmed" not in record
        assert not judge.calls

async def test_duo_role_deadline_uses_resolved_sdk_model_timeout(tmp_path, monkeypatch):
    simulate_candidate_sandbox(monkeypatch)
    monkeypatch.delenv("OPENCOLLAB_LLM_TIMEOUT", raising=False)
    monkeypatch.delenv("OPENCOLLAB_PROVIDER_ERROR_TIME_BUDGET", raising=False)
    repo = _repository(tmp_path / "repo", both_pass=False)
    command = f"{shlex.quote(sys.executable)} -m pytest -q -p no:cacheprovider test_public.py"
    _script_sessions(monkeypatch, repo / "source.py", command)
    deadlines = []
    original = _dual_coder.coder_role_timeout_seconds

    def record_deadline(ctx):
        deadline = original(ctx)
        deadlines.append(deadline)
        return deadline

    monkeypatch.setattr(_dual_coder, "coder_role_timeout_seconds", record_deadline)
    app = OpenCollab(repo, model="scripted-local-model", provider="openai", config={
        "llm_timeout": 2400, "provider_error_time_budget": 600,
    })
    result = await app.workflow(
        "duo", {"goal": "value() must return 3", "allow_unisolated_shell": True},
        budget=10_000, max_steps=8, trace=False,
    )

    assert result.ok and result.output["adopted"] == "B"
    assert deadlines == [3060, 3060]

async def test_runtime_resolves_cli_profile_name_in_composition_root(tmp_path, monkeypatch):
    observed = []
    original = workflow_session.build_session

    def build(**kwargs):
        observed.append(kwargs["agent_profile"])
        return original(**kwargs, llm=_ScriptedJudge(file_evidence=False))

    monkeypatch.setattr(workflow_session, "build_session", build)

    async def flow(ctx, args):
        assert await ctx.agent("Read the role context", tools=[]) == "Role context received"
        return {"profile": "single2"}

    result = await run_workflow(
        flow, {}, cfg={"model": "scripted-local-model", "provider": "openai", "api_key": None, "budget": 10_000},
        workspace=str(tmp_path), agent_profile="single2", max_steps=3, trace=False,
    )
    assert result == {"profile": "single2"}
    assert [profile.name for profile in observed] == ["single2"]

@pytest.mark.parametrize("profile", [None, "single2"])
@pytest.mark.parametrize(("filename", "desired"), [
    ("app.conf", "enabled=true\n"),
    ("report.csv", "item,count\nready,3\n"),
])
async def test_duo_delivers_task_configuration_and_data_artifacts(tmp_path, monkeypatch, profile, filename, desired):
    simulate_candidate_sandbox(monkeypatch)
    monkeypatch.delenv("OPENCOLLAB_UNBOUNDED_LIMITS", raising=False)
    repo = tmp_path / "artifacts"
    repo.mkdir()
    _git(repo, "init", "-q")
    _git(repo, "config", "user.name", "Test")
    _git(repo, "config", "user.email", "test@example.invalid")
    (repo / filename).write_text("initial\n")
    (repo / "test_delivery.py").write_text(
        "from pathlib import Path\n\ndef test_delivery():\n"
        f"    assert Path({filename!r}).read_text() == {desired!r}\n"
    )
    (repo / ".gitignore").write_text("__pycache__/\n.pytest_cache/\n")
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", "\u521d\u59cb\u4ea4\u4ed8\u6837\u4f8b")
    command = f"{shlex.quote(sys.executable)} -m pytest -q -rA -p no:cacheprovider test_delivery.py"
    original = workflow_session.build_session
    calls = []

    class Solver:
        def __init__(self, role):
            self.role = role
            self.step = 0

        def context_window(self):
            return 1_048_576

        async def complete(self, messages, tools=None, **kwargs):
            assert (repo / filename).read_text() == "initial\n"
            self.step += 1
            if self.step == 1:
                assert "configuration, dependencies" in str(messages)
                if profile == "single2":
                    system = messages[0]["content"]
                    assert system.startswith(SINGLE2_SYSTEM_PROMPT)
                    assert "Modify source, configuration, or other delivery files" in system
                return _tool_response("file_write", {
                    "path": filename, "mode": "create",
                    "content": "partial\n" if self.role == "A" else desired,
                }, self.step)
            if self.step == 2:
                return _tool_response("bash", {"command": command}, self.step)
            return LLMResponse(content="Requested artifact retained", usage=Usage(5, 3))

    def build(**kwargs):
        role = "A" if not calls else "B"
        calls.append(role)
        return original(**kwargs, llm=Solver(role))

    monkeypatch.setattr(workflow_session, "build_session", build)
    result = await OpenCollab(repo, provider="openai", model="scripted-model").workflow(
        "duo", {"goal": f"Produce {filename} with the requested content", "allow_unisolated_shell": True},
        agent_profile=profile, budget=10_000, max_steps=5, trace=False,
    )
    assert result.ok and result.output["status"] == "done"
    assert result.output["selection_reason"] == "same-command-public-red"
    assert result.output["adopted"] == "B"
    assert calls == ["A", "B"]
    assert (repo / filename).read_text() == desired
    assert _git(repo, "diff", "--name-only").strip() == filename

@pytest.mark.parametrize(("submission", "evidence", "budget"), [
    ("task", "green", 20_000),
    ("working_tree", "green", 20_000),
    ("task", "red", 20_000),
    ("task", "stale", 20_000),
    ("task", "empty", 20_000),
    ("task", "green", 20_050),
    ("working_tree", "green", 20_050),
    ("task", "red", 20_050),
    ("task", "stale", 20_050),
    ("task", "empty", 20_050),
    ("task", "green", 22_000),
])
async def test_duo_delivers_current_verified_a_when_budget_refuses_b(
    tmp_path, monkeypatch, submission, evidence, budget,
):
    simulate_candidate_sandbox(monkeypatch)
    monkeypatch.setenv("OPENCOLLAB_BUDGET_NUDGE_MODE", "off")
    monkeypatch.setenv("OPENCOLLAB_WRITE_NUDGE_MODE", "off")
    repo = _repository(tmp_path / "repo", both_pass=False)
    if evidence == "empty":
        (repo / "test_public.py").write_text(
            "from source import value\n\ndef test_public():\n    assert value() == 1\n"
        )
        _git(repo, "add", "test_public.py")
        _git(repo, "commit", "-qm", "Test the baseline")
    command = f"{shlex.quote(sys.executable)} -m pytest -q -rA -p no:cacheprovider test_public.py"
    initial_worktrees = _git(repo, "worktree", "list", "--porcelain")
    preparing, finish_preparation = asyncio.Event(), asyncio.Event()
    prepare_prompt = "Summarize the release notes."
    calls = []

    def request(messages):
        prompt = next(row["content"] for row in messages if row["role"] == "user")
        if prepare_prompt in prompt:
            return "prepare", 0
        role = "A" if "You are candidate A" in prompt else "B"
        return role, sum(row["role"] == "tool" for row in messages)

    class Model:
        def estimate_request_tokens(self, messages, tools, **kwargs):
            role, step = request(messages)
            if role == "prepare":
                return 80
            if role == "B":
                return 100
            if step < 2:
                return 3_800
            if evidence == "stale" and step == 2:
                return 500
            # Account for the preparation and two tool requests, leaving 21 output tokens at 20,000.
            return 11_639 if evidence == "stale" else 12_199

        async def complete(self, messages, tools=None, *, max_output_tokens, **kwargs):
            role, step = request(messages)
            calls.append((role, step))
            inputs = self.estimate_request_tokens(messages, tools)
            if role == "prepare":
                preparing.set()
                await finish_preparation.wait()
                return LLMResponse(content="Release notes prepared.", usage=Usage(inputs, 20))
            if step == 0 or (role == "A" and evidence == "stale" and step == 2):
                if role == "A" and evidence == "empty":
                    response = _tool_response("file_read", {"path": "source.py"}, step)
                else:
                    value = 3 if role == "A" and step == 0 and evidence != "red" else 2
                    response = _tool_response("file_write", {
                        "path": "source.py", "mode": "create", "content": f"def value():\n    return {value}\n",
                    }, step)
                response.usage = Usage(inputs, 60 if step == 2 else 40)
                return response
            if step == 1:
                response = _tool_response("bash", {"command": command}, step)
                response.usage = Usage(inputs, 40)
                return response
            outputs = 21 if role == "A" else max_output_tokens
            return LLMResponse(content="I ran the public test.", usage=Usage(inputs, outputs))

    async def flow(ctx, args):
        preparation = asyncio.create_task(ctx.agent_run(prepare_prompt, budget=12_000, tools=[]))

        async def run_after_preparation():
            finish_preparation.set()
            assert (await preparation).output == "Release notes prepared."
            return await duo(ctx, args)

        try:
            await asyncio.wait_for(preparing.wait(), 5)
            assert ctx.tokens_remaining() == budget - 12_000
            return (await ctx.parallel([run_after_preparation]))[0]
        finally:
            finish_preparation.set()
            await preparation

    artifacts = tmp_path / "artifacts"
    result = await OpenCollab(repo, model="scripted-local-model", config={"max_output_tokens": 128}).workflow(
        flow, {"goal": "Make value() return 3", "submission_mode": submission},
        llm=Model(), budget=budget, max_steps=5, concurrency=2, timeout=20, trace=True,
        artifacts=artifacts, limit_mode="explicit",
    )
    runs_b = budget >= 22_000
    output = result.output
    if evidence == "green":
        assert result.status == "completed"
        assert output["status"] == "done" and output["submission_mode"] == submission
        assert output["adopted"] == output["winner"] == "A"
        assert output["adoption_attempts"] == ["A"]
        assert output["judge_used"] is False and output["judge_result"] is None
        record, = output["candidates"]["A"]["public_test_records"]
        assert record["verified"] is True and record["applicability"] == "current"
        b = output["candidates"]["B"]
        if runs_b:
            assert output["selection_reason"] == "same-command-public-red"
            assert "status" not in b
            assert b["nonempty"] is True
            assert b["public_test_records"][0]["exit_code"] == 1
        else:
            assert output["selection_reason"] == "candidate-b-budget-exhausted"
            assert (b["status"], b["reason"], b["nonempty"]) == ("skipped", "budget_exceeded", False)
            assert b["changed_paths"] == b["public_test_records"] == []
            assert b["diff_bytes"] == 0 and b["public_command"] == ""
    else:
        assert (result.status, result.reason, output["status"]) == ("stopped", "budget_exceeded", "budget_exceeded")

    assert any(role == "B" for role, _step in calls) is runs_b
    assert _git(repo, "worktree", "list", "--porcelain") == initial_worktrees
    source = (repo / "source.py").read_text()
    assert source == ("def value():\n    return 3\n" if evidence == "green" else "def value():\n    return 1\n")
    verified = subprocess.run(shlex.split(command), cwd=repo, capture_output=True, text=True)
    assert verified.returncode == (0 if evidence in {"green", "empty"} else 1), verified.stdout + verified.stderr

    manifest = json.loads((artifacts / "workflow.json").read_text())
    assert manifest["evidence_complete"] is True
    assert manifest["tokens_spent"] == result.tokens
    if not runs_b:
        assert result.tokens == 20_000
    traces = [json.loads(line) for line in (artifacts / "orchestration.jsonl").read_text().splitlines()]
    refusals = [row["payload"]["label"] for row in traces if row["type"] == "budget_refusal"]
    assert refusals == (["dual-coder-contract-b"] if budget == 20_000 else [])
    executed = [row["payload"]["result"] for row in traces if row["type"] == "tool_exec"
                and row["payload"]["tool"] == "bash"]
    assert [line.splitlines()[0] for line in executed] == (
        ["Exit code: 0", "Exit code: 1"] if runs_b else [f"Exit code: {int(evidence == 'red')}"]
    )


async def test_duo_preserves_reported_failure_when_same_check_later_skips(tmp_path, monkeypatch):
    simulate_candidate_sandbox(monkeypatch)
    monkeypatch.setenv("PYTEST_DISABLE_PLUGIN_AUTOLOAD", "1")
    monkeypatch.setenv("OPENCOLLAB_BUDGET_NUDGE_MODE", "off")
    monkeypatch.setenv("OPENCOLLAB_WRITE_NUDGE_MODE", "off")
    repo = _repository(tmp_path / "repo", both_pass=False)
    (repo / "test_public.py").write_text(
        "from pathlib import Path\nimport pytest\nfrom source import value\n\n"
        "def test_inventory():\n"
        "    attempted = Path('.dependency-checked')\n"
        "    if value() != 3 and attempted.exists():\n"
        "        pytest.skip('Inventory backend suspended checks after its first failed attempt.')\n"
        "    attempted.touch()\n"
        "    assert value() == 3\n",
        encoding="utf-8",
    )
    with (repo / ".gitignore").open("a", encoding="utf-8") as ignored:
        ignored.write(".dependency-checked\n")
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", "Add inventory dependency test")
    index = (repo / ".git/index").read_bytes()
    worktrees = _git(repo, "worktree", "list", "--porcelain")
    command = shlex.join([sys.executable, "-m", "pytest", "-q", "-rA", "-p", "no:cacheprovider", "test_public.py"])
    judge_calls = []

    class Model:
        def context_window(self):
            return 100_000

        async def complete(self, messages, **kwargs):
            prompt = next(message["content"] for message in messages if message["role"] == "user")
            role = next((role for role in "AB" if f"You are candidate {role}," in prompt), None)
            if role is None:
                judge_calls.append(prompt)
                raise RuntimeError("Temporary adjudicator outage")
            step = sum(message["role"] == "tool" for message in messages)
            if step == 0:
                value = 3 if role == "A" else 2
                return _tool_response("file_write", {
                    "path": "source.py", "mode": "create", "overwrite": True,
                    "content": f"def value():\n    return {value}\n",
                }, step)
            if step in (1, 2):
                return _tool_response("bash", {"command": command}, step)
            return LLMResponse(content=f"Candidate {role} finished.", usage=Usage(5, 3))

    result = await OpenCollab(repo, model="local-model").workflow(
        "duo", {"goal": "Return the verified inventory value 3."}, llm=Model(),
        budget=20_000, max_steps=8, trace=False, timeout=35, limit_mode="explicit",
    )
    assert result.ok and result.output["status"] == "done"
    records = {role: candidate["public_test_records"] for role, candidate in result.output["candidates"].items()}
    assert [(row["exit_code"], row["verified"]) for row in records["A"]] == [(0, True), (0, True)]
    assert [(row["exit_code"], row["verified"]) for row in records["B"]] == [(1, False), (0, False)]
    assert all(row["applicability"] == "current" for row in records["B"])
    assert result.output["adopted"] == "A"
    assert result.output["selection_reason"] == "same-command-public-red" and not judge_calls
    verified = subprocess.run(
        [sys.executable, "-B", "-c", "from source import value; assert value() == 3"],
        cwd=repo, capture_output=True, text=True,
    )
    assert verified.returncode == 0, verified.stderr
    assert (repo / ".git/index").read_bytes() == index
    assert _git(repo, "worktree", "list", "--porcelain") == worktrees
    assert not (repo / ".dependency-checked").exists()


@pytest.mark.parametrize("attempts,adopts,reported_failure", [
    pytest.param(((1, "test_public.py", -1), (12, "test_public.py", 0)), True, None, id="retry-passed"),
    pytest.param(((12, "test_public.py", 0), (1, "test_public.py", -1)), False, None, id="latest-timeout"),
    pytest.param(((1, "test_other.py", -1), (12, "test_public.py", 0)), False, None, id="unrelated-timeout"),
    pytest.param(((12, "test_skipped.py", 0), (12, "test_public.py", 0)), False, None, id="all-skipped"),
    pytest.param(((12, "test_other.py", 1), (12, "test_public.py", 0)), False, None, id="confirmed-failure"),
    pytest.param(((12, "test_public.py", 1), (12, "test_public.py", 0)), False, "clipped", id="clipped-failure"),
    pytest.param(
        ((5, "test_public.py", -1), (12, "test_public.py", 0)), False, "timeout", id="reported-before-timeout",
    ),
])
async def test_duo_budget_fallback_after_a_public_test_retry(tmp_path, monkeypatch, attempts, adopts, reported_failure):
    simulate_candidate_sandbox(monkeypatch)
    monkeypatch.delenv("OPENCOLLAB_UNBOUNDED_LIMITS", raising=False)
    monkeypatch.setenv("OPENCOLLAB_BUDGET_NUDGE_MODE", "off")
    monkeypatch.setenv("OPENCOLLAB_WRITE_NUDGE_MODE", "off")
    repo = _repository(tmp_path / "repo", both_pass=False)
    test_source = (
        "import time\nfrom source import value\n\n"
        "def test_result():\n    time.sleep(1.4)\n    assert value() == 3\n"
    )
    raw_records = []
    if reported_failure is not None:
        decide = _candidate_records._verified_for_budget_fallback

        def capture(candidate):
            raw_records.extend(candidate.test_records)
            return decide(candidate)

        monkeypatch.setattr(_candidate_records, "_verified_for_budget_fallback", capture)
        diagnostics = (
            "    if not ready: print('fixture diagnostics ' * 60000)\n"
            if reported_failure == "clipped" else ""
        )
        test_source = (
            "from pathlib import Path\nfrom source import value\n\n"
            "def test_result():\n"
            "    marker = Path('.dependency-warmed')\n"
            "    ready = marker.exists()\n"
            "    marker.touch()\n"
            f"{diagnostics}"
            "    assert ready, 'Dependency is still warming up.'\n"
            "    assert value() == 3\n"
        )
        with (repo / ".gitignore").open("a", encoding="utf-8") as ignored:
            ignored.write(".dependency-warmed\n")
    if reported_failure == "timeout":
        (repo / "conftest.py").write_text(
            "import sys\nimport time\nfrom pathlib import Path\n"
            "def pytest_configure(config):\n"
            "    config._first_public_check = not Path('.dependency-warmed').exists()\n"
            "def pytest_unconfigure(config):\n"
            "    if config._first_public_check:\n"
            "        sys.stdout.flush()\n"
            "        time.sleep(8)\n",
            encoding="utf-8",
        )
    (repo / "test_public.py").write_text(test_source, encoding="utf-8")
    (repo / "test_other.py").write_text(test_source.replace("== 3", "== 4"), encoding="utf-8")
    (repo / "test_skipped.py").write_text(
        "import pytest\n\ndef test_export():\n    pytest.skip('Export is unavailable in this build')\n",
        encoding="utf-8",
    )
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", "Add public checks")
    worktrees = _git(repo, "worktree", "list", "--porcelain")
    command = [sys.executable, "-m", "pytest", "-q", "-rA", "-p", "no:cacheprovider"]
    if reported_failure is not None:
        command.append("-s")
    if reported_failure == "timeout":
        command.insert(1, "-u")
    calls = []

    class Model:
        def estimate_request_tokens(self, messages, tools, **kwargs):
            return (3_000, 3_000, 3_000, 10_859)[sum(row["role"] == "tool" for row in messages)]

        async def complete(self, messages, tools=None, **kwargs):
            prompt = next(message["content"] for message in messages if message["role"] == "user")
            assert "You are candidate A" in prompt
            step = sum(row["role"] == "tool" for row in messages)
            calls.append(step)
            inputs = self.estimate_request_tokens(messages, tools)
            if step == 3:
                return LLMResponse(content="Public tests finished.", usage=Usage(inputs, 21))
            if step == 0:
                response = _tool_response("file_write", {
                    "path": "source.py", "mode": "create", "content": "def value():\n    return 3\n",
                }, step)
            else:
                timeout, target, _ = attempts[step - 1]
                response = _tool_response("bash", {
                    "command": shlex.join([*command, target]), "timeout": timeout,
                }, step)
            response.usage = Usage(inputs, 40)
            return response

    artifacts = tmp_path / "artifacts"
    result = await OpenCollab(repo, model="scripted-local-model", config={"max_output_tokens": 128}).workflow(
        "duo", {"goal": "Make value() return 3."}, llm=Model(), budget=20_000, max_steps=6,
        timeout=30, trace=True, artifacts=artifacts, limit_mode="explicit",
    )

    assert calls == [0, 1, 2, 3]
    trace = [json.loads(line) for line in (artifacts / "orchestration.jsonl").read_text().splitlines()]
    checks = [row["payload"]["result"] for row in trace if row["type"] == "tool_exec"
              and row["payload"]["tool"] == "bash"]
    expected_exit = [status for _, _, status in attempts]
    assert [text.splitlines()[0] for text in checks] == [f"Exit code: {status}" for status in expected_exit]
    assert any("1 passed" in text for text in checks)
    if attempts[0][1] == "test_skipped.py":
        assert "1 skipped" in checks[0]
    if 1 in expected_exit:
        assert any("1 failed" in text for text in checks)
    if reported_failure == "timeout":
        assert "1 failed" in checks[0]
    manifest = json.loads((artifacts / "workflow.json").read_text())
    assert manifest["evidence_complete"] and manifest["tokens_spent"] == result.tokens == 20_000
    assert manifest["status"] == result.status == ("completed" if adopts else "stopped")
    if adopts:
        assert result.output["adopted"] == "A"
        assert result.output["selection_reason"] == "candidate-b-budget-exhausted"
        first, retried = result.output["candidates"]["A"]["public_test_records"]
        assert first["timed_out"] and retried["verified"]
        assert first["command"] == retried["command"]
    else:
        assert result.reason == "budget_exceeded"
    if reported_failure is not None:
        failed, passed = raw_records
        qualifier = "failure_unconfirmed" if reported_failure == "clipped" else "timed_out"
        assert failed[qualifier] and failed["failure_reported"]
        assert failed["applicability"] == "current" and passed["verified"]
        assert failed["command"] == passed["command"] and failed["workspace"] == passed["workspace"]
    assert _git(repo, "worktree", "list", "--porcelain") == worktrees
    expected_value = 3 if adopts else 1
    assert (repo / "source.py").read_text() == f"def value():\n    return {expected_value}\n"
    if reported_failure is None:
        installed = subprocess.run([*command, "test_public.py"], cwd=repo, capture_output=True, text=True)
        assert installed.returncode == (0 if adopts else 1), installed.stdout + installed.stderr


async def test_duo_can_start_b_after_a_budget_refusal_and_reservation_release(tmp_path, monkeypatch):
    simulate_candidate_sandbox(monkeypatch)
    monkeypatch.setenv("OPENCOLLAB_BUDGET_NUDGE_MODE", "off")
    monkeypatch.setenv("OPENCOLLAB_WRITE_NUDGE_MODE", "off")
    repo = _repository(tmp_path / "repo", both_pass=False)
    command = f"{shlex.quote(sys.executable)} -m pytest -q -rA -p no:cacheprovider test_public.py"
    initial_worktrees = _git(repo, "worktree", "list", "--porcelain")
    preparing, release = asyncio.Event(), asyncio.Event()
    prepare_prompt = "Prepare release notes."
    calls = []

    class Model:
        def estimate_request_tokens(self, messages, tools, **kwargs):
            return 100

        async def complete(self, messages, tools=None, **kwargs):
            prompt = next(row["content"] for row in messages if row["role"] == "user")
            if prompt == prepare_prompt:
                calls.append(("prepare", 0))
                preparing.set()
                await release.wait()
                return LLMResponse(content="Notes completed.", usage=Usage(90, 10))
            assert "You are candidate B" in prompt
            step = sum(row["role"] == "tool" for row in messages)
            calls.append(("B", step))
            if step == 0:
                response = _tool_response("file_write", {
                    "path": "source.py", "mode": "create", "content": "def value():\n    return 3\n",
                }, step)
            elif step == 1:
                response = _tool_response("bash", {"command": command}, step)
            else:
                response = LLMResponse(content="Verified three.", usage=Usage(90, 10))
            response.usage = Usage(90, 10)
            return response

    async def flow(ctx, args):
        preparation = asyncio.create_task(ctx.agent_run(prepare_prompt, tools=[], budget=19_950))
        phase = ctx.phase

        async def release_before_b(label):
            await phase(label)
            if label == "dual-coder-b":
                release.set()
                assert (await preparation).output == "Notes completed."
                assert ctx.tokens_remaining() == 19_900

        monkeypatch.setattr(ctx, "phase", release_before_b)
        try:
            await asyncio.wait_for(preparing.wait(), 5)
            assert ctx.tokens_remaining() == 50
            return await duo(ctx, args)
        finally:
            release.set()
            await preparation

    result = await OpenCollab(repo, model="scripted-local-model", config={"max_output_tokens": 128}).workflow(
        flow, {"goal": "Make value() return 3"},
        llm=Model(), budget=20_000, concurrency=2, max_steps=5, timeout=20,
        trace=False, limit_mode="explicit",
    )
    assert result.ok and result.output["status"] == "done"
    assert calls == [("prepare", 0), ("B", 0), ("B", 1), ("B", 2)]
    assert result.tokens == 400
    assert result.output["adopted"] == "B" and result.output["selection_reason"] == "only-b-nonempty"
    assert result.output["candidates"]["B"]["public_test_records"][0]["verified"]
    assert (repo / "source.py").read_text() == "def value():\n    return 3\n"
    assert _git(repo, "worktree", "list", "--porcelain") == initial_worktrees


async def test_duo_stops_when_verified_budget_fallback_cannot_be_adopted(tmp_path, monkeypatch):
    simulate_candidate_sandbox(monkeypatch)
    monkeypatch.setenv("OPENCOLLAB_BUDGET_NUDGE_MODE", "off")
    monkeypatch.setenv("OPENCOLLAB_WRITE_NUDGE_MODE", "off")
    repo = _repository(tmp_path / "repo", both_pass=False)
    package = repo / "catalog"
    package.mkdir()
    (package / "__init__.py").touch()
    (repo / "test_public.py").write_text(
        "def test_catalog_entry():\n"
        "    from catalog.labels import entry\n"
        "    assert entry() == 'ready'\n",
        encoding="utf-8",
    )
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", "Set up catalog")
    worktrees_before = _git(repo, "worktree", "list", "--porcelain")
    command = [sys.executable, "-B", "-m", "pytest", "-q", "-rA", "-p", "no:cacheprovider", "test_public.py"]
    calls = []

    class Model:
        def estimate_request_tokens(self, messages, tools, **kwargs):
            # The final reply uses the rest of the 20,000-token budget.
            return (3_800, 3_800, 12_299)[sum(row["role"] == "tool" for row in messages)]

        async def complete(self, messages, tools=None, **kwargs):
            prompt = next(row["content"] for row in messages if row["role"] == "user")
            assert "You are candidate A" in prompt
            step = sum(row["role"] == "tool" for row in messages)
            calls.append(step)
            inputs = self.estimate_request_tokens(messages, tools)
            if step == 0:
                response = _tool_response("file_write", {
                    "path": "catalog/labels.py", "mode": "create",
                    "content": "def entry():\n    return 'ready'\n",
                }, step)
            elif step == 1:
                response = _tool_response("bash", {"command": shlex.join(command)}, step)
            else:
                return LLMResponse(content="Catalog test passed.", usage=Usage(inputs, 21))
            response.usage = Usage(inputs, 40)
            return response

    artifacts = tmp_path / "artifacts"
    package.chmod(0o555)
    try:
        if os.access(package, os.W_OK):
            pytest.skip("source directory remains writable with read-only permissions")
        result = await OpenCollab(repo, model="scripted-local-model", config={"max_output_tokens": 128}).workflow(
            "duo", {"goal": "Add the catalog entry 'ready'."},
            llm=Model(), budget=20_000, max_steps=5, timeout=20, trace=True,
            artifacts=artifacts, limit_mode="explicit",
        )
    finally:
        package.chmod(0o755)

    assert calls == [0, 1, 2]
    traces = [json.loads(line) for line in (artifacts / "orchestration.jsonl").read_text().splitlines()]
    test_results = [row["payload"]["result"] for row in traces if row["type"] == "tool_exec"
                    and row["payload"]["tool"] == "bash"]
    assert [line.splitlines()[0] for line in test_results] == ["Exit code: 0"]
    assert any(row["type"] == "workflow_log" and "Duo adoption failed (A)" in row["payload"]["message"]
               for row in traces)
    assert not (package / "labels.py").exists()
    failed_check = subprocess.run(command, cwd=repo, capture_output=True, text=True)
    assert failed_check.returncode == 1 and "No module named 'catalog.labels'" in failed_check.stdout
    assert _git(repo, "status", "--short") == ""
    assert _git(repo, "worktree", "list", "--porcelain") == worktrees_before
    assert (result.status, result.reason, result.tokens) == ("stopped", "budget_exceeded", 20_000)
    assert result.output["status"] == "budget_exceeded"
    manifest = json.loads((artifacts / "workflow.json").read_text())
    assert (manifest["status"], manifest["reason"], manifest["tokens_spent"]) == (
        "stopped", "budget_exceeded", 20_000,
    )
