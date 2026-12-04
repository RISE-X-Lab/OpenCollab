"""Weave performs normal file work, verified repair and managed continuation."""

from __future__ import annotations

import asyncio
import copy
import json
import shlex
import sys
from types import SimpleNamespace

import pytest

from opencollab import OpenCollab
from opencollab.adapters.llm.types import LLMResponse, Usage
from opencollab.bootstrap import _workflow_runtime_session as wiring
from opencollab.builtin_workflows import (
    WeaveAdapter,
    WeaveConfig,
    WeaveGroup,
    WeaveState,
    plan_weave_groups,
    run_weave,
)
from opencollab.builtin_workflows.weave import _execution as weave_execution
from opencollab.tools import builtin_tools, has_pass_evidence
from tests.support.installed_weave_smoke import exercise_weave


class FileModel:
    def __init__(self, initial="wrong\n", repaired="correct\n"):
        self.initial = initial
        self.repaired = repaired
        self.calls = []

    async def complete(self, messages, tools=None, **kwargs):
        self.calls.append(copy.deepcopy(messages))
        if any(message["role"] == "tool" for message in messages):
            return LLMResponse(content="file saved", usage=Usage(4, 2), finish_reason="stop")
        prompt = next(message["content"] for message in messages if message["role"] == "user")
        content = self.repaired if "repair-stage" in prompt else self.initial
        return LLMResponse(tool_calls=[{
            "id": f"write-{len(self.calls)}", "type": "function", "function": {
                "name": "file_write", "arguments": json.dumps({
                    "path": "result.txt", "mode": "create", "overwrite": True, "content": content,
                }),
            },
        }], usage=Usage(4, 2), finish_reason="tool_calls")

class FileChecks(WeaveAdapter):
    def __init__(self, workspace):
        (workspace / "check_result.py").write_text(
            "from pathlib import Path\n"
            "with Path('checks-ran.txt').open('a') as stream:\n"
            "    stream.write('executed\\n')\n"
            "assert Path('result.txt').read_text() == 'correct\\n'\n"
            "print('RESULT_OK')\n",
            encoding="utf-8",
        )
        super().__init__(check_commands=[{
            "command": f"{shlex.quote(sys.executable)} check_result.py", "expected_output": "RESULT_OK",
        }], tools=list(builtin_tools("file_read", "file_write", headless=False)))
        self.workspace = workspace
        self.saved = []
        self.updates = []
        self.checks = []

    def repair_prompt(self, check, state):
        return "repair-stage writes the corrected result.txt"

    def source_snapshot(self):
        path = self.workspace / "result.txt"
        return {"result.txt": path.read_bytes()} if path.exists() else {}

    def save_state(self, data):
        self.saved.append(copy.deepcopy(data))

    def on_update(self, kind, state, data):
        self.updates.append((kind, copy.deepcopy(data)))

    async def verify(self, ctx, targets, seconds):
        check = await super().verify(ctx, targets, seconds)
        self.checks.append(check)
        return check

def _client(workspace):
    return OpenCollab(workspace, model="local-file-model", config={"max_output_tokens": 128})

def _config(**overrides):
    values = {"main_budget": 10_000, "max_steps": 12, "output_reserve_tokens": 128,
              "max_repair_rounds": 2, "repair_reserve": 2_000, "cleanup_seconds": .2}
    values.update(overrides)
    return WeaveConfig(**values)

async def test_sdk_named_weave_writes_shared_files_in_independent_sessions(tmp_path):
    report = await exercise_weave(tmp_path)
    assert report["model_calls"] == 5
    assert report["tokens"] == 30
    assert report["checks"] >= 2

@pytest.mark.parametrize("commands", [
    [], [""], ["true"], ["python --help"], ["python -m pytest --collect-only"],
    [{"command": "python --help", "expected_output": "usage"}],
    [{"command": "python -m pytest --collect-only", "expected_output": "collected"}],
])
async def test_missing_or_nonexecuting_check_never_verifies_delivery(tmp_path, commands):
    result = await _client(tmp_path).workflow(
        "weave", {
            "groups": [{"id": "file", "prompt": "write-stage writes result.txt"}],
            "check_commands": commands,
            "config": {"max_steps": 4, "max_repair_rounds": 0},
        }, llm=FileModel(initial="correct\n"), budget=20_000, limit_mode="explicit", trace=False,
    )
    assert result.ok, (result.reason, result.output)
    assert (tmp_path / "result.txt").read_text() == "correct\n"
    assert result.output["status"] == "unverified"
    assert result.output["delivery_ok"] is False
    assert result.output["verification"]["executed"] is False

async def test_successful_command_without_behavior_evidence_is_unverified(tmp_path):
    command = f"{shlex.quote(sys.executable)} -c 'print(123)'"
    model = FileModel(initial="correct\n")
    result = await _client(tmp_path).workflow(
        "weave", {
            "groups": [{"id": "file", "prompt": "write-stage writes result.txt"}],
            "check_commands": [command],
        }, llm=model, budget=20_000, limit_mode="explicit", trace=False,
    )
    assert result.ok
    assert result.output["status"] == "unverified"
    assert result.output["delivery_ok"] is False
    checks = result.output["verification"]["report"]["checks"]
    assert checks[0]["executed"] is True and checks[0]["exit_code"] == 0
    assert checks[0]["ok"] is False
    assert "123" in checks[0]["output"]
    assert not result.output["repair_rounds"]
    assert len(model.calls) == 2

@pytest.mark.parametrize("passed", [False, True], ids=["failed-tests", "passed-tests"])
@pytest.mark.parametrize("expected", ["RESOURCE_VERSION=1", "RESOURCE_VERSION=2"], ids=["matching", "mismatching"])
@pytest.mark.parametrize("capture", ["", "-s "], ids=["captured", "live"])
async def test_native_tests_and_expected_output_jointly_verify_delivery(tmp_path, passed, expected, capture):
    (tmp_path / "test_result.py").write_text(
        "def test_result():\n"
        "    print('RESOURCE_VERSION=1')\n"
        f"    assert {passed!r}\n",
        encoding="utf-8",
    )
    command = f"{shlex.quote(sys.executable)} -m pytest -q {capture}-p no:cacheprovider test_result.py"
    result = await _client(tmp_path).workflow(
        "weave", {
            "groups": [{"id": "file", "prompt": "write-stage writes result.txt"}],
            "check_commands": [{"command": command, "expected_output": expected}],
            "config": {"max_steps": 4, "max_repair_rounds": 0},
        }, llm=FileModel(initial="correct\n"), budget=20_000, limit_mode="explicit", timeout=15, trace=False,
    )
    assert result.ok
    row = result.output["verification"]["report"]["checks"][0]
    assert row["executed"] is True
    assert row["exit_code"] == (0 if passed else 1)
    assert row["test_records"]
    assert all(record["verified"] is passed for record in row["test_records"])
    assert row["expected_output"] == expected
    assert row["matched"] is (expected == "RESOURCE_VERSION=1")
    assert row["ok"] is (passed and row["matched"])
    assert result.output["delivery_ok"] is row["ok"]

@pytest.mark.parametrize(
    ("filename", "config", "prefix", "options", "show_passed_output"),
    [
        pytest.param("pytest.ini", "[pytest]\n", "", "", False, id="default"),
        pytest.param("selected.ini", "[pytest]\naddopts = -rA\n", "", "-c selected.ini", False, id="ini"),
        pytest.param("selected.ini", "[pytest]\naddopts = -rA\n", "", "-c selected.ini -rP", True, id="ini-explicit"),
        pytest.param(
            "selected.ini", "[pytest] # options [shared]\naddopts = -rP\n", "", "-c selected.ini", False,
            id="ini-section-comment",
        ),
        pytest.param(
            "setup.cfg", "[tool:pytest]\naddopts = -rP\n", "", "--config-file=setup.cfg", False, id="cfg",
        ),
        pytest.param(
            "pyproject.toml", '[tool.pytest.ini_options]\naddopts = "-rA"\n', "", "-c pyproject.toml",
            False, id="toml",
        ),
        pytest.param(
            "pytest.toml", '[pytest]\naddopts = ["-rP"]\n', "", "-c pytest.toml",
            False, id="toml-array",
            marks=pytest.mark.skipif(int(pytest.__version__.split(".")[0]) < 9, reason="native pytest TOML"),
        ),
        pytest.param("pytest.ini", "[pytest]\n", "PYTEST_ADDOPTS='-q -rA' ", "", False, id="environment-report"),
        pytest.param("pytest.ini", "[pytest]\n", "env PYTEST_ADDOPTS='-qrP' ", "", False, id="env-wrapper-report"),
        pytest.param("pytest.ini", "[pytest]\n", "PYTEST_ADDOPTS=-q ", "", False, id="environment-quiet"),
        pytest.param(
            "pytest.ini", "[pytest]\n", "PYTEST_ADDOPTS='-o addopts=-rP' ", "", False, id="environment-override",
        ),
        pytest.param(
            "selected.ini", "[pytest]\naddopts = -rA\n", "", "-c selected.ini -o addopts=-rs",
            True, id="override-config-report",
        ),
        pytest.param(
            "selected.ini", "[pytest]\naddopts = -rA\n", "PYTEST_ADDOPTS='-c selected.ini' ", "-rs",
            True, id="command-overrides-environment-config-report",
        ),
        pytest.param(
            "pytest.ini", "[pytest]\n", "", '-r "$report_flags"', True, id="report-shell-variable",
        ),
        pytest.param(
            "pytest.ini", "[pytest]\n", "", '-o "addopts=$report_options"',
            True, id="override-shell-variable",
        ),
    ],
)
async def test_native_pytest_reporting_uses_explicit_command_options(
    tmp_path, monkeypatch, filename, config, prefix, options, show_passed_output,
):
    monkeypatch.setenv("report_flags", "P")
    monkeypatch.setenv("report_options", "-rP")
    (tmp_path / filename).write_text(config, encoding="utf-8")
    (tmp_path / "test_result.py").write_text(
        "from pathlib import Path\n"
        "def test_result():\n"
        "    assert Path('result.txt').read_text() == 'correct\\n'\n"
        "    print('Calculated inventory total is 42')\n",
        encoding="utf-8",
    )
    command = (
        f"{prefix}PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 {shlex.quote(sys.executable)} "
        f"-B -m pytest -p no:cacheprovider {options} test_result.py"
    )
    result = await _client(tmp_path).workflow(
        "weave", {
            "groups": [{"id": "file", "prompt": "write-stage writes result.txt"}],
            "check_commands": [command],
            "config": {"max_steps": 4, "max_repair_rounds": 0},
        }, llm=FileModel(initial="correct\n"), budget=20_000, limit_mode="explicit", trace=False,
    )
    assert result.ok and result.output["delivery_ok"]
    row, = result.output["verification"]["report"]["checks"]
    assert row["executed"] and row["exit_code"] == 0
    assert "PASSED test_result.py::test_result" in row["output"]
    assert ("Calculated inventory total is 42" in row["output"]) is show_passed_output

@pytest.mark.parametrize(("prefix", "options", "config_options"), [
    ("", "-c selected.ini", ""),
    ("", "--config-file=selected.ini", ""),
    ("PYTEST_ADDOPTS='-c selected.ini' ", "", ""),
    ("PYTEST_ADDOPTS='-o cache_dir=.local-cache' ", "", ""),
    ("PYTEST_ADDOPTS=-rs ", "", ""),
    ("", "-c selected.ini", "addopts = -rP\n"),
    ("PYTEST_ADDOPTS=-rP ", "", ""),
    ("PYTEST_ADDOPTS=-rN ", "-c selected.ini", "addopts = -rP\n"),
])
async def test_native_pytest_concise_options_verify_nested_suite(tmp_path, prefix, options, config_options):
    (tmp_path / "selected.ini").write_text("[pytest]\n" + config_options, encoding="utf-8")
    (tmp_path / "child_suite.py").write_text(
        "from pathlib import Path\n"
        "def test_child():\n"
        "    assert Path('result.txt').read_text() == 'correct\\n'\n"
        "    Path('child-ran.txt').write_text('yes')\n",
        encoding="utf-8",
    )
    child_args = ["-B", "-m", "pytest", "-q", "-p", "no:cacheprovider", "child_suite.py"]
    (tmp_path / "test_harness.py").write_text(
        "import os\n"
        "import subprocess\n"
        "import sys\n"
        "def test_harness():\n"
        "    env = {**os.environ, 'PYTEST_ADDOPTS': ''}\n"
        f"    subprocess.run([sys.executable, *{child_args!r}], check=True, env=env)\n",
        encoding="utf-8",
    )
    command = (
        f"{prefix}PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 {shlex.quote(sys.executable)} "
        f"-B -m pytest -p no:cacheprovider {options} test_harness.py"
    )
    result = await _client(tmp_path).workflow(
        "weave", {
            "groups": [{"id": "file", "prompt": "write-stage writes result.txt"}],
            "check_commands": [command],
            "config": {"max_steps": 4, "max_repair_rounds": 0},
        }, llm=FileModel(initial="correct\n"), budget=20_000, limit_mode="explicit", trace=False,
    )
    assert result.ok and result.output["delivery_ok"]
    assert (tmp_path / "child-ran.txt").read_text(encoding="utf-8") == "yes"
    row, = result.output["verification"]["report"]["checks"]
    assert row["exit_code"] == 0
    assert row["executed_command"].endswith(" -rap")
    assert "Captured stdout call" not in row["output"]

@pytest.mark.parametrize(("outer_color", "child_color", "child_passed", "outer_passed", "capture", "quiet_child"), [
    ("no", "no", True, True, "", False),
    ("no", "yes", True, True, "", False),
    ("yes", "no", True, True, "", False),
    ("yes", "yes", True, True, "", False),
    ("no", "yes", False, True, "", False),
    ("no", "yes", True, False, "", False),
    ("no", "yes", True, True, "-s", False),
    ("no", "yes", False, True, "-rA", False),
    ("no", "yes", False, True, "-qrA", False),
    ("no", "yes", False, True, "-o addopts=-rA", False),
    ("no", "yes", False, True, "--override-ini=addopts=-rA", False),
    ("no", "no", True, True, "--show-capture=all", False),
    ("no", "no", True, True, "--show-capture=no", False),
    ("no", "yes", False, True, "--show-capture=no", False),
    ("yes", "no", True, True, "--show-capture=no", False),
    ("yes", "yes", True, False, "--show-capture=no", False),
    ("no", "no", True, True, "-rA", True),
])
async def test_named_weave_requires_one_pytest_result_for_nested_checks(
    tmp_path, outer_color, child_color, child_passed, outer_passed, capture, quiet_child,
):
    (tmp_path / "child_suite.py").write_text(
        "from pathlib import Path\n"
        "def test_child():\n"
        "    print('Checking the generated result.txt')\n"
        "    Path('child-ran.txt').write_text('yes')\n"
        "    assert Path('result.txt').read_text() == 'correct\\n'\n",
        encoding="utf-8",
    )
    child_args = ["-B", "-m", "pytest", "-q", "-rA", f"--color={child_color}",
                  "-p", "no:cacheprovider", "child_suite.py"]
    if quiet_child:
        child_args.append("-q")
    expected_exit = 0 if child_passed == outer_passed else 1
    (tmp_path / "test_harness.py").write_text(
        "import subprocess\n"
        "import sys\n"
        "def test_harness():\n"
        f"    result = subprocess.run([sys.executable, *{child_args!r}])\n"
        f"    assert result.returncode == {expected_exit}\n",
        encoding="utf-8",
    )
    capture_option = f"{capture} " if capture else ""
    command = (
        f"PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 {shlex.quote(sys.executable)} -B -m pytest -q "
        f"{capture_option}--color={outer_color} -p no:cacheprovider test_harness.py"
    )
    model = FileModel(initial="correct\n" if child_passed else "wrong\n")
    result = await _client(tmp_path).workflow(
        "weave", {
            "groups": [{"id": "file", "prompt": "write-stage writes result.txt"}],
            "check_commands": [command],
            "config": {"max_steps": 4, "max_repair_rounds": 0},
        }, llm=model, budget=20_000, limit_mode="explicit", trace=False,
    )
    assert result.ok
    assert (tmp_path / "child-ran.txt").read_text() == "yes"
    row, = result.output["verification"]["report"]["checks"]
    assert row["executed"] is True
    assert row["exit_code"] == (0 if outer_passed else 1)
    expected_captures = {
        "": 0 if outer_passed else 2,
        "-s": 1,
        "--show-capture=no": 0,
    }.get(capture, 2)
    assert row["output"].count("Captured stdout call") == expected_captures
    record, = row["test_records"]
    verified = outer_passed and (capture in {"", "--show-capture=no"} or quiet_child)
    assert record["verified"] is verified
    assert result.output["delivery_ok"] is verified
    assert not has_pass_evidence(row["exit_code"], row["output"], target="child_suite.py::test_child")

@pytest.mark.parametrize("capture", ["", "-rA ", "--show-capture=no "], ids=["default", "show-capture", "hide-capture"])
async def test_named_weave_rejects_a_second_pytest_result_from_a_terminal_hook(tmp_path, capture):
    (tmp_path / "test_result.py").write_text(
        "from pathlib import Path\n"
        "def test_result():\n"
        "    print('Checking result.txt')\n"
        "    assert Path('result.txt').read_text() == 'correct\\n'\n",
        encoding="utf-8",
    )
    (tmp_path / "child_suite.py").write_text(
        "from pathlib import Path\n"
        "def test_secondary():\n"
        "    assert Path('result.txt').read_text().isupper()\n",
        encoding="utf-8",
    )
    child_args = ["-B", "-m", "pytest", "-q", "-rA", "--color=yes", "-p", "no:cacheprovider", "child_suite.py"]
    (tmp_path / "conftest.py").write_text(
        "from pathlib import Path\n"
        "import subprocess\n"
        "import sys\n"
        "def pytest_terminal_summary(config, terminalreporter):\n"
        "    if config.args == ['test_result.py']:\n"
        "        terminalreporter.flush()\n"
        f"        secondary = subprocess.run([sys.executable, *{child_args!r}])\n"
        "        Path('secondary-exit.txt').write_text(str(secondary.returncode))\n",
        encoding="utf-8",
    )
    command = (
        f"PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 {shlex.quote(sys.executable)} -B -m pytest -q "
        f"{capture}--color=no -p no:cacheprovider test_result.py"
    )
    result = await _client(tmp_path).workflow(
        "weave", {
            "groups": [{"id": "file", "prompt": "write-stage writes result.txt"}],
            "check_commands": [command],
            "config": {"max_steps": 4, "max_repair_rounds": 0},
        }, llm=FileModel(initial="correct\n"), budget=20_000, limit_mode="explicit", timeout=15, trace=False,
    )
    assert result.ok
    assert (tmp_path / "secondary-exit.txt").read_text() == "1"
    row, = result.output["verification"]["report"]["checks"]
    assert row["executed"] is True
    assert row["exit_code"] == 0
    assert "PASSED test_result.py::test_result" in row["output"]
    assert "FAILED" in row["output"] and "test_secondary" in row["output"]
    record, = row["test_records"]
    assert record["verified"] is False
    assert result.output["delivery_ok"] is False

@pytest.mark.parametrize("expected", ["no tests ran", "RESOURCE_VERSION=2"])
async def test_zero_collected_tests_with_expected_text_never_verifies_delivery(tmp_path, expected):
    (tmp_path / "empty_tests").mkdir()
    command = f"{shlex.quote(sys.executable)} -m pytest -q empty_tests"
    model = FileModel(initial="correct\n")
    result = await _client(tmp_path).workflow(
        "weave", {
            "groups": [{"id": "file", "prompt": "write-stage writes result.txt"}],
            "check_commands": [{"command": command, "expected_output": expected}],
        }, llm=model, budget=20_000, limit_mode="explicit", trace=False,
    )
    assert result.ok
    assert result.output["status"] == "unverified"
    assert result.output["delivery_ok"] is False
    checks = result.output["verification"]["report"]["checks"]
    assert checks[0]["executed"] is True
    assert checks[0]["exit_code"] == 5
    assert "no tests ran" in checks[0]["output"]
    assert not result.output["repair_rounds"]
    assert len(model.calls) == 2


@pytest.mark.parametrize("scenario", ["skipped", "missing-test", "missing-command"])
async def test_weave_keeps_delivery_unverified_when_the_check_cannot_test_it(tmp_path, scenario):
    adapter = FileChecks(tmp_path)
    (tmp_path / "test_inventory.py").write_text(
        "import pytest\n"
        "@pytest.mark.skip(reason='external fixture unavailable')\n"
        "def test_inventory():\n"
        "    raise AssertionError('test body did not run')\n",
        encoding="utf-8",
    )
    target = "missing_inventory_test.py" if scenario == "missing-test" else "test_inventory.py"
    command = f"{shlex.quote(sys.executable)} -m pytest -q -p no:cacheprovider {target}"
    if scenario == "missing-command":
        command = "./not_installed_inventory_check"
    adapter.check_commands = ({"command": command, "expected_output": "INVENTORY_OK"},)
    model = FileModel(initial="correct\n", repaired="unnecessary rewrite\n")

    async def flow(ctx, _args):
        return await run_weave(
            ctx, [WeaveGroup("inventory", "write-stage")], config=_config(max_repair_rounds=1), adapter=adapter,
        )

    result = await _client(tmp_path).workflow(flow, llm=model, budget=20000, limit_mode="explicit", trace=False)
    assert result.ok and result.output["status"] == "unverified"
    assert (tmp_path / "result.txt").read_text(encoding="utf-8") == "correct\n"
    assert result.tokens == 12 and len(model.calls) == 2
    assert not result.output["repair_rounds"]
    check = adapter.checks[-1]
    row, = check.report["checks"]
    assert row["executed"] and row["evidence_incomplete"] and not row["ok"]
    assert row["exit_code"] == {"skipped": 0, "missing-test": 4, "missing-command": 127}[scenario]
    assert not check.repair_targets

@pytest.mark.parametrize("unbounded", [False, True])
async def test_real_sessions_preserve_weighted_finite_and_unbounded_allowances(tmp_path, monkeypatch, unbounded):
    monkeypatch.setenv("OPENCOLLAB_UNBOUNDED_LIMITS", str(unbounded).lower())
    adapter = FileChecks(tmp_path)
    model = FileModel(initial="correct\n")
    config = _config(main_budget=None, budget=None if unbounded else 10_000)

    async def flow(ctx, _args):
        return await run_weave(ctx, [
            WeaveGroup("first", "first-stage", weight=1),
            WeaveGroup("second", "second-stage", weight=3),
        ], config=config, adapter=adapter)

    result = await _client(tmp_path).workflow(
        flow, llm=model, budget=20_000, limit_mode="environment" if unbounded else "explicit", trace=False,
    )
    assert result.ok and result.output["delivery_ok"] is True
    assert result.tokens == 24
    groups = result.output["groups"]
    if unbounded:
        assert result.output["state"]["budget_total"] is None
        assert all(group["result"]["hard_budget_tokens"] is None for group in groups.values())
        assert all(group["result"]["soft_budget_tokens"] is None for group in groups.values())
    else:
        assert result.output["state"]["budget_total"] == 10_000
        assert groups["1"]["result"]["hard_budget_tokens"] == 2_000
        assert groups["2"]["result"]["hard_budget_tokens"] == 7_988
        assert result.output["total_tokens"] == 24

async def test_failed_executable_check_is_repaired_in_a_new_session(tmp_path, monkeypatch):
    adapter = FileChecks(tmp_path)
    model = FileModel()
    sessions = []
    build = wiring.build_session

    def capture(**kwargs):
        session = build(**kwargs)
        sessions.append(session)
        return session

    monkeypatch.setattr(wiring, "build_session", capture)

    async def flow(ctx, _args):
        return await run_weave(ctx, [WeaveGroup("result", "write-stage writes result.txt")],
                                   config=_config(), adapter=adapter)

    result = await _client(tmp_path).workflow(
        flow, llm=model, budget=20_000, limit_mode="explicit", agent_profile="single2", trace=False,
    )
    assert result.ok, (result.reason, result.output)
    assert result.output["delivery_ok"] is True, result.output
    assert (tmp_path / "result.txt").read_text() == "correct\n"
    assert adapter.checks[0].executed and not adapter.checks[0].ok
    assert adapter.checks[-1].executed and adapter.checks[-1].ok
    assert len([kind for kind, _data in adapter.updates if kind == "repair_started"]) == 1
    assert len(sessions) == 2 and sessions[0] is not sessions[1]
    assert result.output["groups"]["1"]["result"]["session_id"] != result.output["repair_rounds"][0]["session_id"]
    assert len(model.calls) == 4 and result.tokens == 24
    assert "write-stage" not in str(model.calls[2])

async def test_unavailable_repair_time_leaves_the_repair_available_on_resume(tmp_path):
    adapter = FileChecks(tmp_path)
    model = FileModel()
    config = _config(wall_seconds=10, repair_agent_time_reserve=10, max_repair_rounds=1)
    state = None

    async def flow(ctx, _args):
        return await run_weave(ctx, [WeaveGroup("result", "write-stage")],
                               adapter=adapter, config=config, state=state)

    options = dict(llm=model, budget=20_000, limit_mode="explicit", trace=False, run_id="resume-with-repair-time")
    first = await _client(tmp_path).workflow(flow, **options)
    assert first.ok and first.output["status"] == "failed"
    assert first.output["repair_stop_reason"] == "budget_or_time_reserve"
    assert first.output["repair_rounds"] == []
    assert all(check.executed and not check.ok for check in adapter.checks)
    assert len(adapter.checks) == 2
    assert not any(kind == "repair_started" for kind, _ in adapter.updates)
    assert (tmp_path / "result.txt").read_text() == "wrong\n"
    assert len(model.calls) == 2 and first.tokens == 12

    state = WeaveState(json.loads(json.dumps(adapter.saved[-1])))
    config = _config(wall_seconds=10, max_repair_rounds=1)
    adapter = FileChecks(tmp_path)
    resumed = await _client(tmp_path).workflow(flow, **options)
    assert resumed.ok and resumed.output["delivery_ok"]
    assert resumed.output["repair_stop_reason"] == "passed"
    assert len(resumed.output["repair_rounds"]) == 1
    assert len(model.calls) == 4 and resumed.tokens == 12 and resumed.output["total_tokens"] == 24
    assert len(adapter.checks) == 2 and adapter.checks[-1].passed
    assert (tmp_path / "result.txt").read_text() == "correct\n"

@pytest.mark.parametrize("interrupt_during_agent", [False, True], ids=["preparing", "running"])
async def test_only_started_repair_consumes_round_on_cancellation(tmp_path, interrupt_during_agent):
    entering = asyncio.Event()
    adapter = FileChecks(tmp_path)
    config = _config(max_repair_rounds=1)
    state = None

    class Interruptible(FileModel):
        async def complete(self, messages, **kwargs):
            response = await super().complete(messages, **kwargs)
            if state is None and interrupt_during_agent and any(
                row["role"] == "user" and "repair-stage" in row["content"] for row in messages
            ):
                entering.set()
                await asyncio.Future()
            return response

    async def flow(ctx, _args):
        if state is None and not interrupt_during_agent:
            phase = ctx.phase

            async def pause_in_preparation(title):
                await phase(title)
                if title == "Repair round 1":
                    entering.set()
                    await asyncio.Future()

            ctx.phase = pause_in_preparation
        return await run_weave(ctx, [WeaveGroup("result", "write-stage")],
                               adapter=adapter, config=config, state=state)

    model = Interruptible()
    options = dict(llm=model, budget=20_000, limit_mode="explicit", trace=False, run_id="cancelled-repair-admission")
    running = asyncio.create_task(_client(tmp_path).workflow(flow, **options))
    try:
        await asyncio.wait_for(entering.wait(), 8)
    finally:
        running.cancel()
        with pytest.raises(asyncio.CancelledError):
            await running
    state = WeaveState(json.loads(json.dumps(adapter.saved[-1])))
    assert state.data["status"] == "cancelled"
    rounds = state.data["repair_rounds"]
    if interrupt_during_agent:
        assert len(rounds) == 1 and rounds[0]["status"] == "running"
    else:
        assert rounds == []

    resumed = await _client(tmp_path).workflow(flow, **options)
    assert resumed.ok
    if interrupt_during_agent:
        assert resumed.output["repair_rounds"][0]["status"] == "interrupted"
        assert resumed.output["repair_stop_reason"] == "round_limit"
        assert not resumed.output["delivery_ok"] and len(model.calls) == 3
    else:
        assert resumed.output["delivery_ok"] and resumed.output["repair_stop_reason"] == "passed"
        assert len(model.calls) == 4
        assert (tmp_path / "result.txt").read_text() == "correct\n"

async def test_repair_start_save_failure_prevents_the_model_request(tmp_path):
    storage_error = OSError("Cannot write repair progress")

    class FailingAdapter(FileChecks):
        fail_next_save = False

        def on_update(self, kind, state, data):
            super().on_update(kind, state, data)
            if kind == "repair_started":
                self.fail_next_save = True

        def save_state(self, data):
            if self.fail_next_save:
                self.fail_next_save = False
                raise storage_error
            super().save_state(data)

    model = FileModel()
    adapter = FailingAdapter(tmp_path)

    async def flow(ctx, _args):
        return await run_weave(ctx, [WeaveGroup("result", "write-stage")], config=_config(), adapter=adapter)

    result = await _client(tmp_path).workflow(
        flow, llm=model, budget=20_000, limit_mode="explicit", trace=False,
    )
    assert result.error is storage_error
    assert result.tokens == 12 and len(model.calls) == 2
    assert (tmp_path / "result.txt").read_text() == "wrong\n"
    assert adapter.saved[-1]["repair_rounds"] == []

@pytest.mark.parametrize("changed", [False, True])
async def test_completed_native_edit_extends_soft_allowance_within_the_same_session(tmp_path, changed):
    if not changed:
        (tmp_path / "result.txt").write_text("correct\n")

    class ProgressChecks(WeaveAdapter):
        def __init__(self):
            super().__init__(check_commands=FileChecks(tmp_path).check_commands)
            self.extensions = []
            self.session_ids = set()

        def on_update(self, kind, state, data):
            if kind == "budget_extended":
                self.extensions.append(copy.deepcopy(data))

        def on_event(self, phase, event):
            if event.session_id:
                self.session_ids.add(event.session_id)

    class ExpensiveFileModel(FileModel):
        async def complete(self, messages, tools=None, **kwargs):
            response = await super().complete(messages, tools, **kwargs)
            response.usage = Usage(8_000, 500)
            return response

    adapter, model = ProgressChecks(), ExpensiveFileModel(initial="correct\n")

    async def flow(ctx, _args):
        return await run_weave(ctx, [WeaveGroup("result", "write-stage")],
                                   config=_config(main_budget=10_000, extension_tokens=8_000), adapter=adapter)

    result = await _client(tmp_path).workflow(
        flow, llm=model, budget=20_000, limit_mode="explicit", agent_profile="single2", trace=False,
    )
    assert result.ok and result.output["delivery_ok"] is True, (result.reason, result.output)
    assert (tmp_path / "result.txt").read_text() == "correct\n"
    assert len(model.calls) == (2 if changed else 1)
    assert result.tokens == (17_000 if changed else 8_500)
    assert len(adapter.session_ids) == 1, (result.output, adapter.extensions)
    assert not result.output["repair_rounds"]
    if changed:
        assert adapter.extensions and all(data["same_session"] is True for data in adapter.extensions)
        assert all(data["old_cap"] < data["new_cap"] <= data["hard_cap"] for data in adapter.extensions)
        assert result.output["groups"]["1"]["result"]["soft_budget_tokens"] > 10_000
    else:
        assert not adapter.extensions
        assert result.output["groups"]["1"]["result"]["soft_budget_tokens"] == 10_000
        assert result.output["groups"]["1"]["result"]["status"] == "stopped"

async def test_executed_failures_stop_finite_repairs_after_measured_stagnation(tmp_path):
    adapter, model = FileChecks(tmp_path), FileModel(repaired="wrong\n")

    async def flow(ctx, _args):
        return await run_weave(ctx, [WeaveGroup("result", "write-stage")],
                                   config=_config(max_repair_rounds=5, stagnant_round_limit=2), adapter=adapter)

    result = await _client(tmp_path).workflow(
        flow, llm=model, budget=20_000, limit_mode="explicit", agent_profile="single2", trace=False,
    )
    assert result.ok
    assert result.output["status"] == "failed" and result.output["delivery_ok"] is False
    assert result.output["repair_stop_reason"] == "rounds_without_observable_progress"
    rounds = result.output["repair_rounds"]
    assert len(rounds) == 2 and rounds[-1]["stagnant_rounds"] == 2
    assert len({row["session_id"] for row in rounds}) == 2
    assert len(model.calls) == 6 and result.tokens == 36
    assert len(adapter.checks) == 4 and all(check.executed and not check.ok for check in adapter.checks)
    assert (tmp_path / "checks-ran.txt").read_text().splitlines() == ["executed"] * 4
    assert (tmp_path / "result.txt").read_text() == "wrong\n"

async def test_edit_to_ancestor_rechecks_transitive_dependent_targets(tmp_path):
    (tmp_path / "check_targets.py").write_text(
        "from pathlib import Path\n"
        "assert Path('a.txt').read_text() in ('original\\n', 'changed\\n')\n"
        "for name in ('b', 'c'):\n"
        "    path = Path(name + '.txt')\n"
        "    if path.exists():\n"
        "        assert path.read_text() == name + '\\n'\n"
        "print('FILES_CHECKED')\n",
        encoding="utf-8",
    )

    class TargetChecks(WeaveAdapter):
        def __init__(self):
            super().__init__(check_commands=[{
                "command": f"{shlex.quote(sys.executable)} check_targets.py", "expected_output": "FILES_CHECKED",
            }], tools=list(builtin_tools("file_write", headless=False)))
            self.targets = []

        def source_snapshot(self):
            return {path.name: path.read_bytes() for path in tmp_path.glob("*.txt")}

        async def verify(self, ctx, targets, seconds):
            self.targets.append(targets)
            return await super().verify(ctx, targets, seconds)

    class TargetModel(FileModel):
        async def complete(self, messages, tools=None, **kwargs):
            self.calls.append(copy.deepcopy(messages))
            if any(message["role"] == "tool" for message in messages):
                return LLMResponse(content="saved", usage=Usage(4, 2), finish_reason="stop")
            prompt = next(message["content"] for message in messages if message["role"] == "user")
            stage = prompt.splitlines()[0]
            path, content = {
                "stage-A": ("a.txt", "original\n"), "stage-B": ("b.txt", "b\n"),
                "stage-C": ("c.txt", "c\n"), "stage-D": ("a.txt", "changed\n"),
            }[stage]
            return LLMResponse(tool_calls=[{
                "id": f"write-{len(self.calls)}", "type": "function", "function": {
                    "name": "file_write", "arguments": json.dumps({
                        "path": path, "mode": "create", "overwrite": True, "content": content,
                    }),
                },
            }], usage=Usage(4, 2), finish_reason="tool_calls")

    adapter, model = TargetChecks(), TargetModel()

    async def flow(ctx, _args):
        return await run_weave(ctx, [
            WeaveGroup("A", "stage-A", targets=("a",), resources=("a.txt",)),
            WeaveGroup("B", "stage-B", targets=("b",), resources=("b.txt",), dependencies=("A",)),
            WeaveGroup("C", "stage-C", targets=("c",), resources=("c.txt",), dependencies=("B",)),
            WeaveGroup("D", "stage-D", targets=("d",), resources=("a.txt",)),
        ], config=_config(max_steps=16), adapter=adapter)

    result = await _client(tmp_path).workflow(
        flow, llm=model, budget=30_000, limit_mode="explicit", agent_profile="single2", trace=False,
    )
    assert result.ok and result.output["delivery_ok"] is True, result.output
    assert adapter.targets[3] == ("a", "b", "c", "d")
    assert adapter.targets[-1] is None
    assert (tmp_path / "a.txt").read_text() == "changed\n"
    assert len(result.output["groups"]) == 4
    assert result.tokens == len(model.calls) * 6 > 0

async def test_planned_dependency_cycle_executes_one_shared_session_then_its_dependent(tmp_path):
    (tmp_path / "check_cycle.py").write_text(
        "from pathlib import Path\n"
        "assert Path('a.txt').read_text() == 'a\\n'\n"
        "assert Path('b.txt').read_text() == 'b\\n'\n"
        "if Path('c.txt').exists():\n"
        "    assert Path('c.txt').read_text() == 'a+b\\n'\n"
        "with Path('checks-ran.txt').open('a') as stream:\n"
        "    stream.write('executed\\n')\n"
        "print('CYCLE_FILES_OK')\n",
        encoding="utf-8",
    )

    class CycleChecks(WeaveAdapter):
        def __init__(self):
            super().__init__(check_commands=[{
                "command": f"{shlex.quote(sys.executable)} check_cycle.py", "expected_output": "CYCLE_FILES_OK",
            }], tools=list(builtin_tools("file_read", "file_write", headless=False)))
            self.targets, self.prompts = [], []

        def group_prompt(self, group, state):
            prompt = super().group_prompt(group, state)
            self.prompts.append(prompt)
            return prompt

        def source_snapshot(self):
            return {path.name: path.read_bytes() for path in tmp_path.glob("[abc].txt")}

        async def verify(self, ctx, targets, seconds):
            self.targets.append(targets)
            return await super().verify(ctx, targets, seconds)

    class CycleModel(FileModel):
        async def complete(self, messages, tools=None, **kwargs):
            self.calls.append(copy.deepcopy(messages))
            prompt = next(message["content"] for message in messages if message["role"] == "user")
            results = [message for message in messages if message["role"] == "tool"]
            if "cycle-A" in prompt:
                assert "cycle-B" in prompt
                calls = [] if results else [
                    ("file_write", {"path": "a.txt", "mode": "create", "content": "a\n"}),
                    ("file_write", {"path": "b.txt", "mode": "create", "content": "b\n"}),
                ]
            elif not results:
                calls = [("file_read", {"path": "a.txt"}), ("file_read", {"path": "b.txt"})]
            elif len(results) == 2:
                assert "a" in str(results[0]["content"]) and "b" in str(results[1]["content"])
                calls = [("file_write", {"path": "c.txt", "mode": "create", "content": "a+b\n"})]
            else:
                calls = []
            if not calls:
                return LLMResponse(content="files saved", usage=Usage(4, 2), finish_reason="stop")
            return LLMResponse(tool_calls=[{
                "id": f"call-{len(self.calls)}-{number}", "type": "function", "function": {
                    "name": name, "arguments": json.dumps(arguments),
                },
            } for number, (name, arguments) in enumerate(calls)], usage=Usage(4, 2), finish_reason="tool_calls")

    groups = [
        WeaveGroup("A", "cycle-A creates a.txt", targets=("target-a",), dependencies=("B",)),
        WeaveGroup("B", "cycle-B creates b.txt", targets=("target-b",), dependencies=("A",)),
        WeaveGroup("C", "cycle-C reads both files and creates c.txt", targets=("target-c",), dependencies=("B",)),
    ]
    planned = plan_weave_groups(groups)
    assert len(planned) == 2
    assert planned[0].targets == ("target-a", "target-b")
    assert planned[1].dependencies == ("target-b",)
    adapter, model = CycleChecks(), CycleModel()

    async def flow(ctx, _args):
        return await run_weave(ctx, planned, config=_config(), adapter=adapter)

    result = await _client(tmp_path).workflow(
        flow, llm=model, budget=30_000, limit_mode="explicit", agent_profile="single2", trace=False,
    )
    assert result.ok and result.output["delivery_ok"] is True, (result.reason, result.output)
    assert len(result.output["groups"]) == 2
    assert len({row["result"]["session_id"] for row in result.output["groups"].values()}) == 2
    assert "cycle-A" in adapter.prompts[0] and "cycle-B" in adapter.prompts[0]
    assert "cycle-C" in adapter.prompts[1]
    assert adapter.targets[:2] == [("target-a", "target-b"), ("target-a", "target-b", "target-c")]
    assert (tmp_path / "c.txt").read_text() == "a+b\n"
    assert (tmp_path / "checks-ran.txt").read_text().splitlines() == ["executed"] * 3
    assert len(model.calls) == 5 and result.tokens == 30

@pytest.mark.parametrize("failure_hook", ["save_state", "on_update"])
async def test_state_and_update_callback_failures_retain_execution_failure(tmp_path, failure_hook):
    class BrokenPersistence(FileChecks):
        def save_state(self, data):
            if failure_hook == "save_state":
                raise OSError("controlled persistence failure")
            super().save_state(data)

        def on_update(self, kind, state, data):
            if failure_hook == "on_update":
                raise RuntimeError("controlled update failure")
            super().on_update(kind, state, data)

    adapter = BrokenPersistence(tmp_path)
    model = FileModel(initial="correct\n")

    async def flow(ctx, _args):
        return await run_weave(ctx, [WeaveGroup("result", "write-stage")],
                                   config=_config(), adapter=adapter)

    result = await _client(tmp_path).workflow(flow, llm=model, budget=20_000, trace=False)
    assert result.status == "failed", (result.status, result.output)
    assert result.error is not None
    assert "controlled" in str(result.error)
    assert not (tmp_path / "result.txt").exists()
    assert not adapter.checks

@pytest.mark.parametrize("failure_hook", ["on_event", "group_generated"])
async def test_observation_failure_after_real_generation_prevents_verified_handoff(tmp_path, failure_hook):
    class BrokenObservation(FileChecks):
        def on_event(self, phase, event):
            if failure_hook == "on_event" and event.type == "usage":
                raise OSError("controlled event observer failure")

        def on_update(self, kind, state, data):
            if failure_hook == "group_generated" and kind == "group_generated":
                raise OSError("controlled generated observer failure")
            super().on_update(kind, state, data)

    adapter = BrokenObservation(tmp_path)
    model = FileModel(initial="correct\n")

    async def flow(ctx, _args):
        return await run_weave(ctx, [WeaveGroup("result", "write-stage")],
                                   config=_config(), adapter=adapter)

    result = await _client(tmp_path).workflow(
        flow, llm=model, budget=20_000, limit_mode="explicit", trace=False,
    )
    assert result.status == "failed", (result.reason, result.output)
    assert (tmp_path / "result.txt").read_text() == "correct\n"
    assert len(model.calls) == 2
    assert not adapter.checks
    assert adapter.saved[-1]["status"] == "failed"
    assert adapter.saved[-1]["delivery_ok"] is False
    assert WeaveState(adapter.saved[-1]).tokens == 12

async def test_cancelled_generated_group_resumes_at_executed_check(tmp_path):
    checking, settled = asyncio.Event(), asyncio.Event()

    class InterruptedCheck(FileChecks):
        async def verify(self, ctx, targets, seconds):
            checking.set()
            try:
                await asyncio.Event().wait()
            finally:
                settled.set()

    interrupted = InterruptedCheck(tmp_path)
    model = FileModel(initial="correct\n")

    async def first(ctx, _args):
        return await run_weave(ctx, [WeaveGroup("result", "write-stage")],
                                   config=_config(), adapter=interrupted)

    running = asyncio.create_task(_client(tmp_path).workflow(
        first, llm=model, budget=20_000, limit_mode="explicit", run_id="resume-file-task", trace=False,
    ))
    await asyncio.wait_for(checking.wait(), 3)
    running.cancel()
    with pytest.raises(asyncio.CancelledError):
        await running
    assert settled.is_set()
    assert (tmp_path / "result.txt").read_text() == "correct\n"
    assert len(model.calls) == 2
    cancelled_checkpoint = interrupted.saved[-1]
    assert cancelled_checkpoint["status"] == "cancelled"
    assert cancelled_checkpoint["error_type"] == "CancelledError"
    state = WeaveState(cancelled_checkpoint)
    original_tokens = state.tokens
    resumed = FileChecks(tmp_path)

    async def second(ctx, _args):
        return await run_weave(ctx, [WeaveGroup("result", "write-stage")],
                                   config=_config(), adapter=resumed, state=state)

    result = await _client(tmp_path).workflow(
        second, llm=model, budget=20_000, limit_mode="explicit", run_id="resume-file-task", trace=False,
    )
    assert result.ok and result.output["delivery_ok"] is True, (result.reason, result.output)
    assert len(model.calls) == 2
    assert result.tokens == 0
    assert state.tokens == original_tokens == 12
    assert resumed.checks and all(check.executed and check.ok for check in resumed.checks)
    assert result.output["state"]["status"] == resumed.saved[-1]["status"] == "completed"
    assert "error_type" not in result.output["state"]
    assert "error_type" not in resumed.saved[-1]
    assert cancelled_checkpoint["error_type"] == "CancelledError"

@pytest.mark.parametrize("repair_passes", [True, False])
@pytest.mark.parametrize("legacy", [False, True])
async def test_cancelled_repair_resumes_at_verification(tmp_path, repair_passes, legacy):
    entering_check = asyncio.Event()
    previous_checks = 2 if repair_passes else 3

    class Interrupted(FileChecks):
        async def verify(self, ctx, targets, seconds):
            if len(self.checks) == previous_checks:
                entering_check.set()
                await asyncio.Event().wait()
            return await super().verify(ctx, targets, seconds)

    model = FileModel(repaired="correct\n" if repair_passes else "wrong\n")
    config = _config(max_repair_rounds=5, stagnant_round_limit=2)
    adapter = Interrupted(tmp_path)
    state = None

    async def flow(ctx, _args):
        return await run_weave(ctx, [WeaveGroup("result", "write-stage")],
                               config=config, adapter=adapter, state=state)

    options = dict(llm=model, budget=20_000, limit_mode="explicit", trace=False,
                   run_id="resume-repair", agent_profile="single2")
    running = asyncio.create_task(_client(tmp_path).workflow(flow, **options))
    try:
        await asyncio.wait_for(entering_check.wait(), 5)
    finally:
        running.cancel()
        with pytest.raises(asyncio.CancelledError):
            await running

    saved = json.loads(json.dumps(adapter.saved[-1]))
    pending = saved["repair_rounds"][-1]
    assert pending["status"] == "running"
    original_result = pending["result"]
    if legacy:
        pending.pop("result")
    state = WeaveState(saved)
    tokens_before = state.tokens
    calls_before = len(model.calls)
    adapter = FileChecks(tmp_path)
    result = await _client(tmp_path).workflow(flow, **options)

    extra_calls = 2 if legacy and not repair_passes else 0
    assert result.ok and result.output["delivery_ok"] is repair_passes
    assert len(model.calls) == calls_before + extra_calls
    assert result.output["total_tokens"] == tokens_before + 6 * extra_calls
    assert result.tokens == 6 * extra_calls
    assert len(adapter.checks) == 1 + extra_calls // 2
    assert all(check.executed for check in adapter.checks)
    rounds = result.output["repair_rounds"]
    assert len(rounds) == len(saved["repair_rounds"]) + extra_calls // 2
    restored = rounds[pending["round"] - 1]
    assert restored["status"] == ("interrupted" if legacy else "completed")
    if not legacy:
        assert restored["session_id"] == original_result["session_id"]
        assert restored["tokens"] == 12 and restored["steps"] == 2
    assert result.output["repair_stop_reason"] == (
        "passed" if repair_passes else "rounds_without_observable_progress"
    )
    if not repair_passes:
        assert rounds[-1]["stagnant_rounds"] == 2

@pytest.mark.parametrize("partial", [False, True])
async def test_skipped_verification_keeps_the_completed_repair_pending(tmp_path, monkeypatch, partial):
    entering_check = asyncio.Event()
    config = _config(max_repair_rounds=3, stagnant_round_limit=1, final_check_time_reserve=5)
    format_runs = tmp_path / "format-ran.txt"
    value_runs = tmp_path / "checks-ran.txt"
    (tmp_path / "check_format.py").write_text(
        "from pathlib import Path\n"
        "with Path('format-ran.txt').open('a') as stream: stream.write('executed\\n')\n"
        "assert Path('result.txt').read_text().endswith('\\n')\n"
        "print('FORMAT_OK')\n",
        encoding="utf-8",
    )

    class Checks(FileChecks):
        def __init__(self, mode=None):
            super().__init__(tmp_path)
            self.mode = mode
            self.check_commands = ({
                "command": f"{shlex.quote(sys.executable)} check_format.py", "expected_output": "FORMAT_OK",
            }, *self.check_commands)

        async def verify(self, ctx, targets, seconds):
            if self.mode == "interrupt" and targets is None and len(self.checks) == 2:
                first = WeaveAdapter(check_commands=self.check_commands[:1])
                assert (await first.verify(ctx, targets, seconds)).passed
                entering_check.set()
                await asyncio.Event().wait()
            if self.mode == "partial" and targets is None:
                previous = format_runs.read_bytes()

                def clock():
                    return 0 if format_runs.read_bytes() == previous else 11

                with monkeypatch.context() as scoped:
                    scoped.setattr(weave_execution, "time", SimpleNamespace(monotonic=clock))
                    return await super().verify(ctx, targets, 10)
            return await super().verify(ctx, targets, seconds)

    adapter = Checks("interrupt")
    model = FileModel(initial="wrong", repaired="wrong\n")
    options = dict(llm=model, budget=20_000, limit_mode="explicit", trace=False,
                   run_id="resume-after-skipped-check", agent_profile="single2")

    async def flow(ctx, args):
        return await run_weave(
            ctx, [WeaveGroup("result", "write-stage")], config=config, adapter=adapter,
            state=WeaveState(args["state"]) if "state" in args else None,
        )

    running = asyncio.create_task(_client(tmp_path).workflow(flow, **options))
    try:
        await asyncio.wait_for(entering_check.wait(), 5)
    finally:
        running.cancel()
        with pytest.raises(asyncio.CancelledError):
            await running

    interrupted = json.loads(json.dumps(adapter.saved[-1]))
    previous_verification = interrupted["verification"]
    assert previous_verification["executed"] and previous_verification["progress_markers"] == []
    pending, = interrupted["repair_rounds"]
    assert pending["result"]["status"] == "completed"
    assert len(model.calls) == 4

    format_before, value_before = format_runs.read_bytes(), value_runs.read_bytes()
    adapter = Checks("partial" if partial else None)
    short = await _client(tmp_path).workflow(
        flow, {"state": interrupted}, timeout=None if partial else 2, **options,
    )
    assert short.ok and short.output["status"] == "unverified"
    assert short.output["repair_stop_reason"] == "environment_or_unverified"
    assert short.tokens == 0 and short.output["total_tokens"] == 24 and len(model.calls) == 4
    assert value_runs.read_bytes() == value_before
    assert format_runs.read_bytes() == format_before + (b"executed\n" if partial else b"")
    saved = json.loads(json.dumps(adapter.saved[-1]))
    assert saved["verification"] == json.loads(json.dumps(short.output["verification"]))
    assert [row["executed"] for row in saved["verification"]["report"]["checks"]] == [partial, False]
    pending_after, = saved["repair_rounds"]
    assert pending_after["status"] == "running" and pending_after["result"] == pending["result"]
    assert "stagnant_rounds" not in pending_after

    adapter = Checks()
    model.repaired = "correct\n"
    resumed = await _client(tmp_path).workflow(flow, {"state": saved}, **options)
    assert resumed.ok and resumed.output["delivery_ok"] is True
    assert resumed.tokens == 12 and resumed.output["total_tokens"] == 36 and len(model.calls) == 6
    assert (tmp_path / "result.txt").read_text() == "correct\n"
    assert len(adapter.checks) == 2 and all(check.executed for check in adapter.checks)
    first, second = resumed.output["repair_rounds"]
    assert first["session_id"] == pending["result"]["session_id"]
    assert first["status"] == second["status"] == "completed"
    assert first["observable_progress"] is True and first["stagnant_rounds"] == 0

async def test_repair_check_timeout_resumes_from_disk(tmp_path):
    checkpoint = tmp_path / "state.json"
    started = tmp_path / "check-started"
    finished = tmp_path / "check-finished"
    script = r"""
from pathlib import Path
from time import sleep

assert Path("result.txt").read_text() == "correct\n"
started = Path("check-started")
if not started.exists():
    started.touch()
    sleep(30)
Path("check-finished").touch()
print("RESULT_OK")
"""

    class DiskChecks(FileChecks):
        def __init__(self):
            super().__init__(tmp_path)
            (tmp_path / "check_result.py").write_text(script, encoding="utf-8")

        def save_state(self, data):
            temporary = checkpoint.with_suffix(".tmp")
            temporary.write_text(json.dumps(data), encoding="utf-8")
            temporary.replace(checkpoint)

    adapter = DiskChecks()
    model = FileModel()
    config = _config(max_repair_rounds=1, stagnant_round_limit=1, final_check_timeout=1)
    options = dict(llm=model, budget=20_000, limit_mode="explicit", trace=False, run_id="resume-timed-out-check")

    async def flow(ctx, args):
        return await run_weave(
            ctx, [WeaveGroup("result", "write-stage")], config=config, adapter=adapter,
            state=WeaveState(args["state"]) if "state" in args else None,
        )

    first = await _client(tmp_path).workflow(flow, **options)
    assert first.ok and first.output["status"] == "unverified"
    assert first.output["repair_stop_reason"] == "environment_or_unverified"
    assert started.is_file() and not finished.exists()
    assert (tmp_path / "result.txt").read_text() == "correct\n"
    assert first.tokens == 24 and len(model.calls) == 4
    assert adapter.checks[1].executed and adapter.checks[1].repair_targets
    assert adapter.checks[-1].executed and not adapter.checks[-1].repair_targets
    assert first.output["verification"]["executed"] is True
    row, = first.output["verification"]["report"]["checks"]
    assert row["executed"] and row["timed_out"] and row["reason"] == "verification command timed out"

    saved = json.loads(checkpoint.read_text(encoding="utf-8"))
    pending, = saved["repair_rounds"]
    assert pending["status"] == "running" and pending["result"]["tokens"] == 12
    assert "stagnant_rounds" not in pending
    assert not any(kind == "repair_finished" for kind, _ in adapter.updates)

    adapter = DiskChecks()
    config.final_check_timeout = 3
    resumed = await _client(tmp_path).workflow(flow, {"state": saved}, **options)
    assert resumed.ok and resumed.output["delivery_ok"] and finished.is_file()
    assert resumed.tokens == 0 and resumed.output["total_tokens"] == 24 and len(model.calls) == 4
    assert len(adapter.checks) == 1 and adapter.checks[0].passed
    repaired, = json.loads(checkpoint.read_text(encoding="utf-8"))["repair_rounds"]
    assert repaired["status"] == "completed" and repaired["session_id"] == pending["result"]["session_id"]
    assert repaired["observable_progress"] and repaired["stagnant_rounds"] == 0
    assert [kind for kind, _ in adapter.updates].count("repair_finished") == 1


@pytest.mark.parametrize("noisy_failure", [False, True], ids=["concise-failure", "truncated-failure"])
async def test_repair_stays_pending_after_truncated_pytest_output(tmp_path, noisy_failure):
    test_file = tmp_path / "test_delivery.py"
    test_file.write_text(
        "from pathlib import Path\n"
        "def test_delivery():\n"
        "    correct = Path('result.txt').read_text() == 'correct\\n'\n"
        f"    if not Path('quiet-logs').exists() and (correct or {noisy_failure!r}):\n"
        "        for index in range(12000):\n"
        "            print(f'Processed example {index:05d}: ' + 'sample ' * 14)\n"
        "    assert correct\n",
        encoding="utf-8",
    )
    command = f"{shlex.quote(sys.executable)} -m pytest -q -s -p no:cacheprovider {test_file.name}"

    class PytestChecks(FileChecks):
        def __init__(self):
            super().__init__(tmp_path)
            self.check_commands = (command,)

    adapter = PytestChecks()
    model = FileModel()
    config = _config(max_repair_rounds=1, stagnant_round_limit=1)

    async def flow(ctx, args):
        return await run_weave(
            ctx, [WeaveGroup("result", "write-stage")], config=config, adapter=adapter,
            state=WeaveState(args["state"]) if "state" in args else None,
        )

    options = dict(llm=model, budget=20_000, limit_mode="explicit", trace=False, run_id="resume-truncated-pytest")
    first = await _client(tmp_path).workflow(flow, **options)
    assert first.ok and first.output["status"] == "unverified"
    assert first.output["repair_stop_reason"] == "environment_or_unverified"
    assert (tmp_path / "result.txt").read_text(encoding="utf-8") == "correct\n"
    assert first.tokens == 24 and len(model.calls) == 4
    failed, = adapter.checks[1].report["checks"]
    assert failed["exit_code"] == 1 and failed["ok"] is False
    assert failed.get("output_truncated", False) is noisy_failure
    assert adapter.checks[1].report["evidence_incomplete"] is False
    assert adapter.checks[1].repair_targets == (command,)
    report = first.output["verification"]["report"]
    assert report["evidence_incomplete"] is True
    truncated, = report["checks"]
    assert truncated["executed"] and truncated["exit_code"] == 0
    assert truncated["output_truncated"] and truncated["reason"] == "verification command output was truncated"
    assert truncated["test_records"][0]["verified"] is False
    assert adapter.checks[-1].repair_targets == ()

    saved = json.loads(json.dumps(adapter.saved[-1]))
    pending, = saved["repair_rounds"]
    assert pending["status"] == "running" and pending["result"]["status"] == "completed"
    assert "stagnant_rounds" not in pending
    assert not any(kind == "repair_finished" for kind, _ in adapter.updates)

    (tmp_path / "quiet-logs").touch()
    adapter = PytestChecks()
    resumed = await _client(tmp_path).workflow(flow, {"state": saved}, **options)
    assert resumed.ok and resumed.output["delivery_ok"] is True
    assert resumed.tokens == 0 and resumed.output["total_tokens"] == 24 and len(model.calls) == 4
    verified, = adapter.checks
    assert verified.passed and verified.report["checks"][0]["test_records"][0]["verified"] is True
    repaired, = resumed.output["repair_rounds"]
    assert repaired["status"] == "completed" and repaired["session_id"] == pending["result"]["session_id"]
    assert repaired["observable_progress"] and repaired["stagnant_rounds"] == 0
    assert [kind for kind, _ in adapter.updates].count("repair_finished") == 1


@pytest.mark.parametrize(("reporting", "failure_output"), [
    pytest.param("-o console_output_style=count", "[2/2]", id="count"),
    pytest.param("-o verbosity_test_cases=1", "test_delivery.py::test_delivery FAILED", id="named"),
    pytest.param("-s -o console_output_style=classic", "\n.F\n", id="classic-live"),
])
async def test_quiet_pytest_failure_is_repaired_before_verification_resumes(
    tmp_path, monkeypatch, reporting, failure_output,
):
    monkeypatch.setenv("PYTEST_DISABLE_PLUGIN_AUTOLOAD", "1")
    (tmp_path / "test_delivery.py").write_text(
        "from pathlib import Path\nimport sys\n"
        "def test_independent():\n"
        "    print('Inventory fixture loaded')\n"
        "    print('Inventory diagnostics', file=sys.stderr)\n"
        "    assert 6 * 7 == 42\n"
        "def test_delivery():\n"
        "    assert Path('result.txt').read_text() == 'correct\\n'\n",
        encoding="utf-8",
    )
    command = f"{shlex.quote(sys.executable)} -m pytest -p no:cacheprovider --color=no"
    quiet = f"{command} -qq --tb=no --no-summary {reporting} test_delivery.py"
    adapter = FileChecks(tmp_path)
    adapter.check_commands = (quiet,)
    model = FileModel()
    config = _config(max_repair_rounds=1)

    async def flow(ctx, args):
        return await run_weave(
            ctx, [WeaveGroup("delivery", "write-stage")], config=config, adapter=adapter,
            state=WeaveState(args["state"]) if "state" in args else None,
        )

    options = dict(llm=model, budget=20_000, limit_mode="explicit", trace=True, run_id="resume-pytest-quiet")
    first_artifacts = tmp_path / "first"
    first = await _client(tmp_path).workflow(flow, artifacts=first_artifacts, **options)
    assert first.ok and first.output["status"] == "unverified"
    failed, = adapter.checks[1].report["checks"]
    assert failed["exit_code"] == 1 and failure_output in failed["output"]
    assert adapter.checks[1].repair_targets == (quiet,)
    assert (tmp_path / "result.txt").read_text(encoding="utf-8") == "correct\n"
    after_repair, = first.output["verification"]["report"]["checks"]
    assert after_repair["exit_code"] == 0 and after_repair["evidence_incomplete"] is True
    assert first.tokens == 24 and len(model.calls) == 4
    manifest = json.loads((first_artifacts / "workflow.json").read_text(encoding="utf-8"))
    assert manifest["tokens_spent"] == first.tokens

    saved = json.loads(json.dumps(adapter.saved[-1]))
    pending, = saved["repair_rounds"]
    assert pending["status"] == "running" and pending["result"]["status"] == "completed"
    adapter = FileChecks(tmp_path)
    adapter.check_commands = (f"{command} -q test_delivery.py",)
    resumed_artifacts = tmp_path / "resumed"
    resumed = await _client(tmp_path).workflow(flow, {"state": saved}, artifacts=resumed_artifacts, **options)
    assert resumed.ok and resumed.output["delivery_ok"] is True
    assert resumed.tokens == 0 and resumed.output["total_tokens"] == 24 and len(model.calls) == 4
    verified, = adapter.checks
    assert verified.report["checks"][0]["test_records"][0]["verified"] is True
    completed, = resumed.output["repair_rounds"]
    assert completed["status"] == "completed" and completed["session_id"] == pending["result"]["session_id"]
    manifest = json.loads((resumed_artifacts / "workflow.json").read_text(encoding="utf-8"))
    assert manifest["tokens_spent"] == resumed.tokens


async def test_truncated_pytest_output_keeps_other_failures_repairable(tmp_path):
    test_file = tmp_path / "test_verbose.py"
    test_file.write_text(
        "from pathlib import Path\n"
        "def test_delivery():\n"
        "    if not Path('quiet-logs').exists():\n"
        "        for index in range(12000):\n"
        "            print(f'Processed example {index:05d}: ' + 'sample ' * 14)\n"
        "    assert 6 * 7 == 42\n",
        encoding="utf-8",
    )
    verbose = f"{shlex.quote(sys.executable)} -m pytest -q -s -p no:cacheprovider {test_file.name}"
    model = FileModel()

    class MixedChecks(FileChecks):
        def __init__(self):
            super().__init__(tmp_path)
            self.check_commands = (*self.check_commands, verbose)

        def repair_prompt(self, check, state):
            model.repaired = "partially corrected\n" if len(state.data["repair_rounds"]) == 1 else "correct\n"
            return super().repair_prompt(check, state)

    adapter = MixedChecks()
    config = _config(max_repair_rounds=2, stagnant_round_limit=2)

    async def flow(ctx, args):
        return await run_weave(
            ctx, [WeaveGroup("result", "write-stage")], config=config, adapter=adapter,
            state=WeaveState(args["state"]) if "state" in args else None,
        )

    options = dict(llm=model, budget=20_000, limit_mode="explicit", trace=False, run_id="mixed-truncated-pytest")
    first = await _client(tmp_path).workflow(flow, **options)
    assert first.ok and first.output["status"] == "unverified"
    assert (tmp_path / "result.txt").read_text(encoding="utf-8") == "correct\n"
    assert first.tokens == 36 and len(model.calls) == 6
    first_repair, second_repair = first.output["repair_rounds"]
    assert first_repair["status"] == "completed" and first_repair["stagnant_rounds"] == 1
    assert second_repair["status"] == "running" and second_repair["result"]["status"] == "completed"
    remaining_failure = adapter.checks[-2]
    assert remaining_failure.repair_targets == (adapter.check_commands[0]["command"],)
    assert remaining_failure.report["evidence_incomplete"] is True
    fixed, truncated = first.output["verification"]["report"]["checks"]
    assert fixed["ok"] is True and truncated["output_truncated"] and truncated["ok"] is False

    saved = json.loads(json.dumps(adapter.saved[-1]))
    (tmp_path / "quiet-logs").touch()
    adapter = MixedChecks()
    resumed = await _client(tmp_path).workflow(flow, {"state": saved}, **options)
    assert resumed.ok and resumed.output["delivery_ok"] is True
    assert resumed.tokens == 0 and len(model.calls) == 6
    original, verified = resumed.output["repair_rounds"]
    assert original == first_repair
    assert verified["status"] == "completed" and verified["session_id"] == second_repair["result"]["session_id"]
    assert verified["observable_progress"] and verified["stagnant_rounds"] == 0


@pytest.mark.parametrize("resume", [False, True], ids=["same-run", "resume"])
async def test_confirmed_failure_guides_repair_after_another_check_times_out(tmp_path, resume):
    (tmp_path / "check_publication.py").write_text(
        "import time\n"
        "from pathlib import Path\n"
        "if Path('result.txt').read_text() == 'partially corrected\\n':\n"
        "    time.sleep(15)\n"
        "print('PUBLICATION_READY')\n",
        encoding="utf-8",
    )
    model = FileModel()

    class MixedChecks(FileChecks):
        def __init__(self):
            super().__init__(tmp_path)
            self.check_commands = (*self.check_commands, {
                "command": f"{shlex.quote(sys.executable)} check_publication.py",
                "expected_output": "PUBLICATION_READY",
            })

        def repair_prompt(self, check, state):
            model.repaired = "partially corrected\n" if len(state.data["repair_rounds"]) == 1 else "correct\n"
            return super().repair_prompt(check, state)

    adapter = MixedChecks()
    config = _config(max_repair_rounds=1 if resume else 2, stagnant_round_limit=2, final_check_timeout=1.5)

    async def flow(ctx, args):
        return await run_weave(
            ctx, [WeaveGroup("result", "write-stage")], config=config, adapter=adapter,
            state=WeaveState(args["state"]) if "state" in args else None,
        )

    options = dict(llm=model, budget=20_000, limit_mode="explicit", trace=False, run_id="mixed-timeout")
    first = await _client(tmp_path).workflow(flow, **options)
    assert first.ok
    mixed = adapter.checks[2]
    failed, timed_out = mixed.report["checks"]
    assert failed["executed"] and failed["exit_code"] == 1 and not failed["ok"]
    assert timed_out["executed"] and timed_out["timed_out"] and not timed_out["ok"]
    assert mixed.repair_targets == (failed["command"],)

    if resume:
        assert first.output["status"] == "unverified" and first.tokens == 24
        assert (tmp_path / "result.txt").read_text(encoding="utf-8") == "partially corrected\n"
        checkpoint = tmp_path / "weave-state.json"
        checkpoint.write_text(json.dumps(adapter.saved[-1]), encoding="utf-8")
        saved = json.loads(checkpoint.read_text(encoding="utf-8"))
        assert saved["repair_rounds"][0]["status"] == "completed"
        config.max_repair_rounds = 2
        adapter = MixedChecks()
        result = await _client(tmp_path).workflow(flow, {"state": saved}, **options)
        assert result.tokens == 12
    else:
        result = first
        assert result.tokens == 36

    assert result.ok and result.output["delivery_ok"]
    assert result.output["total_tokens"] == 36 and len(model.calls) == 6
    assert [row["status"] for row in result.output["repair_rounds"]] == ["completed", "completed"]
    assert all(row["executed"] and row["ok"] for row in result.output["verification"]["report"]["checks"])
    assert (tmp_path / "result.txt").read_text(encoding="utf-8") == "correct\n"


async def test_truncated_nonpytest_exit_five_is_repairable(tmp_path):
    adapter = FileChecks(tmp_path)
    (tmp_path / "check_result.py").write_text(
        "from pathlib import Path\n"
        "if Path('result.txt').read_text() != 'correct\\n':\n"
        "    for index in range(12000):\n"
        "        print(f'Analyzed record {index:05d}: ' + 'unmatched ' * 12)\n"
        "    raise SystemExit(5)\n"
        "print('RESULT_OK')\n",
        encoding="utf-8",
    )
    model = FileModel()

    async def flow(ctx, _args):
        return await run_weave(
            ctx, [WeaveGroup("result", "write-stage")], config=_config(max_repair_rounds=1), adapter=adapter,
        )

    result = await _client(tmp_path).workflow(flow, llm=model, budget=20_000, limit_mode="explicit", trace=False)
    assert result.ok and result.output["delivery_ok"] is True
    assert (tmp_path / "result.txt").read_text(encoding="utf-8") == "correct\n"
    assert result.tokens == 24 and len(model.calls) == 4
    failed, = adapter.checks[1].report["checks"]
    assert failed["exit_code"] == 5 and failed["output_truncated"] and failed["ok"] is False
    assert adapter.checks[1].repair_targets == (failed["command"],)
    repaired, = result.output["repair_rounds"]
    assert repaired["status"] == "completed"


async def test_repair_progress_error_preserves_the_latest_check(tmp_path):
    progress_file = tmp_path / "progress.json"
    progress_file.mkdir()

    class ProgressReport(FileChecks):
        def improved(self, before, after):
            advanced = super().improved(before, after)
            progress_file.write_text(json.dumps(advanced), encoding="utf-8")
            return advanced

    adapter = ProgressReport(tmp_path)
    model = FileModel()

    async def flow(ctx, args):
        state = WeaveState(args["state"]) if "state" in args else None
        return await run_weave(ctx, [WeaveGroup("result", "write-stage")],
                               config=_config(max_repair_rounds=1), adapter=adapter, state=state)

    options = dict(llm=model, budget=20_000, limit_mode="explicit", trace=False, run_id="resume-progress")
    failed = await _client(tmp_path).workflow(flow, **options)
    assert failed.status == "failed" and isinstance(failed.error, IsADirectoryError)
    assert failed.tokens == 24 and len(model.calls) == 4
    assert [check.passed for check in adapter.checks] == [False, False, True]
    assert (tmp_path / "result.txt").read_text(encoding="utf-8") == "correct\n"
    saved = json.loads(json.dumps(adapter.saved[-1]))
    assert saved["status"] == "failed" and saved["delivery_ok"] is False
    assert saved["verification"]["ok"] is True
    pending, = saved["repair_rounds"]
    assert pending["status"] == "running"
    assert pending["before_verification"]["ok"] is False
    events = [(kind, data["number"]) for kind, data in adapter.updates
              if kind in {"check_finished", "repair_finished"}]
    assert events == [("check_finished", 0), ("check_finished", 1)]

    progress_file.rmdir()
    adapter = ProgressReport(tmp_path)
    resumed = await _client(tmp_path).workflow(flow, {"state": saved}, **options)
    assert resumed.ok and resumed.output["delivery_ok"] is True
    assert resumed.tokens == 0 and resumed.output["total_tokens"] == 24 and len(model.calls) == 4
    assert len(adapter.checks) == 1 and adapter.checks[0].passed
    repair, = resumed.output["repair_rounds"]
    assert repair["status"] == "completed" and repair["session_id"] == pending["result"]["session_id"]
    assert repair["observable_progress"] is True and repair["stagnant_rounds"] == 0

async def test_error_checkpoint_preserves_the_verifier_error(tmp_path):
    class Failing(FileChecks):
        async def verify(self, ctx, targets, seconds):
            await super().verify(ctx, targets, seconds)
            raise ValueError("cannot read the verifier report")

        def save_state(self, data):
            if data["status"] == "failed":
                raise OSError("cannot write the stopped snapshot")
            super().save_state(data)

    adapter = Failing(tmp_path)

    async def flow(ctx, _args):
        return await run_weave(ctx, [WeaveGroup("result", "write-stage")],
                               config=_config(), adapter=adapter)

    result = await _client(tmp_path).workflow(
        flow, llm=FileModel(initial="correct\n"), budget=20_000, trace=False,
    )
    assert adapter.checks[0].executed
    assert result.status == "failed" and isinstance(result.error, ValueError)
    assert str(result.error) == "cannot read the verifier report"
    assert any("cannot write the stopped snapshot" in note for note in result.error.__notes__)

@pytest.mark.parametrize("cancelled", [False, True])
async def test_failed_repair_heartbeat_preserves_the_solver_exit(tmp_path, cancelled):
    heartbeat_failed, awaiting_cancel = asyncio.Event(), asyncio.Event()
    errors = []

    class BrokenHeartbeat(FileChecks):
        fail_snapshot = False

        def on_update(self, kind, state, data):
            if kind == "heartbeat" and data["phase"] == "repair-1":
                self.fail_snapshot = True
            super().on_update(kind, state, data)

        def save_state(self, data):
            if self.fail_snapshot:
                self.fail_snapshot = False
                heartbeat_failed.set()
                raise OSError("heartbeat checkpoint unavailable")
            super().save_state(data)

    class WaitingSolver(FileModel):
        async def complete(self, messages, tools=None, **kwargs):
            response = await super().complete(messages, tools, **kwargs)
            prompt = next(message["content"] for message in messages if message["role"] == "user")
            if response.finish_reason == "stop" and prompt.startswith("repair-stage"):
                await asyncio.wait_for(heartbeat_failed.wait(), 5)
                if cancelled:
                    awaiting_cancel.set()
                    await asyncio.Event().wait()
            return response

    adapter, model = BrokenHeartbeat(tmp_path), WaitingSolver()

    async def flow(ctx, _args):
        try:
            return await run_weave(ctx, [WeaveGroup("result", "write-stage")],
                                   config=_config(), adapter=adapter)
        except BaseException as error:
            errors.append(error)
            raise

    running = asyncio.create_task(_client(tmp_path).workflow(
        flow, llm=model, budget=20_000, trace=False,
    ))
    if cancelled:
        try:
            await asyncio.wait_for(awaiting_cancel.wait(), 5)
        finally:
            running.cancel()
            with pytest.raises(asyncio.CancelledError):
                await running
        error, = errors
        assert isinstance(error, asyncio.CancelledError)
        assert any("heartbeat checkpoint unavailable" in note for note in error.__notes__)
        assert adapter.saved[-1]["status"] == "cancelled"
    else:
        result = await running
        assert result.status == "failed" and isinstance(result.error, OSError)
        assert str(result.error) == "heartbeat checkpoint unavailable"
        assert adapter.saved[-1]["status"] == "failed"
    assert (tmp_path / "result.txt").read_text() == "correct\n"

async def test_cancelled_writer_settles_before_return_without_later_group_or_check(tmp_path):
    writing, release, cancelled = asyncio.Event(), asyncio.Event(), asyncio.Event()

    class LateWriter:
        name, description = "late_write", "Write a file during cancellation cleanup"
        parameters = {"type": "object", "properties": {}}

        def to_openai_schema(self):
            return {"type": "function", "function": {
                "name": self.name, "description": self.description, "parameters": self.parameters,
            }}

        async def execute_with_runtime(self, params, runtime):
            writing.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                cancelled.set()
                await release.wait()
                (tmp_path / "result.txt").write_text("late but settled\n")
                return "settled"

    class LateModel(FileModel):
        async def complete(self, messages, tools=None, **kwargs):
            self.calls.append(copy.deepcopy(messages))
            return LLMResponse(tool_calls=[{
                "id": "late", "type": "function", "function": {"name": "late_write", "arguments": "{}"},
            }], usage=Usage(4, 2), finish_reason="tool_calls")

    adapter = FileChecks(tmp_path)
    adapter.tools = lambda _phase: [LateWriter()]
    model = LateModel()

    async def flow(ctx, _args):
        return await run_weave(ctx, [WeaveGroup("first", "write-stage"),
                                        WeaveGroup("later", "later-stage")],
                                   config=_config(cleanup_seconds=1), adapter=adapter)

    running = asyncio.create_task(_client(tmp_path).workflow(
        flow, llm=model, budget=20_000, limit_mode="explicit", trace=False, cleanup_timeout=1,
    ))
    try:
        await asyncio.wait_for(writing.wait(), 3)
        running.cancel()
        await asyncio.wait_for(cancelled.wait(), 3)
        assert not running.done()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await running
        assert (tmp_path / "result.txt").read_text() == "late but settled\n"
        assert len(model.calls) == 1
        assert not adapter.checks
        assert len([kind for kind, _data in adapter.updates if kind == "group_started"]) == 1
    finally:
        release.set()
        if not running.done():
            running.cancel()
        await asyncio.gather(running, return_exceptions=True)
