"""Tests for the ``workflow`` CLI subcommands (list + run).

The registry and runtime are stubbed so no real LLM session is ever built. We
drive the Typer commands through ``CliRunner`` and assert on stdout.
"""

from __future__ import annotations

import json
import re
import sys
from types import SimpleNamespace
from typing import Any

import pytest
from typer.testing import CliRunner

from opencollab.adapters.cli import workflow as workflow_cli
from opencollab.application.workflow_registry import Registry, workflow

runner = CliRunner()

def _stub_registry() -> Registry:
    @workflow(name="alpha", description="the alpha workflow")
    async def a(ctx, args):
        return None

    @workflow(name="beta", description="the beta workflow")
    async def b(ctx, args):
        return None

    reg = Registry()
    reg.register(a.__workflow_spec__)
    reg.register(b.__workflow_spec__)
    return reg

def test_workflow_run_prints_result_as_json(tmp_path, monkeypatch):
    @workflow(name="echo", description="echoes its args")
    async def echo(ctx, args):
        return {"received": args}

    reg = Registry()
    reg.register(echo.__workflow_spec__)
    captured: dict[str, Any] = {}

    def fake_load_registry(workspace="."):
        captured["registry_workspace"] = workspace
        return reg

    monkeypatch.setattr(workflow_cli, "load_registry", fake_load_registry)
    monkeypatch.setattr(workflow_cli, "missing_api_key_for", lambda *a, **k: False)

    async def fake_run_workflow(spec_or_fn, args, **kwargs):
        captured["spec_or_fn"] = spec_or_fn
        captured["args"] = args
        captured["kwargs"] = kwargs
        return SimpleNamespace(output=kwargs["format_output"](await spec_or_fn.fn(object(), args)), stop_reason=None)

    monkeypatch.setattr(workflow_cli, "run_workflow", fake_run_workflow)

    workspace = tmp_path / "example-workspace"
    workspace.mkdir()
    result = runner.invoke(
        workflow_cli.app,
        [
            "run",
            "echo",
            "--args",
            '{"name": "bob"}',
            "--budget",
            "50000",
            "--concurrency",
            "2",
            "--task-concurrency",
            "5",
            "--cleanup-timeout",
            "7.5",
            "--workspace",
            str(workspace),
        ],
    )

    assert result.exit_code == 0
    payload = json.loads(_last_json_block(result.stdout))
    assert payload == {"received": {"name": "bob"}}
    assert captured["args"] == {"name": "bob"}
    assert captured["kwargs"]["budget"] == 50000
    assert captured["kwargs"]["max_concurrency"] == 2
    assert captured["kwargs"]["task_concurrency"] == 5
    assert captured["kwargs"]["cleanup_timeout"] == 7.5
    assert captured["kwargs"]["return_details"] is True
    assert captured["registry_workspace"] == str(workspace)

def test_load_registry_resolves_relative_directory_from_workspace(tmp_path, monkeypatch):
    project = tmp_path / "project"
    workflow_dir = project / "custom-workflows"
    workflow_dir.mkdir(parents=True)
    (workflow_dir / "example.py").write_text(
        "\n".join(
            [
                "from opencollab.application.workflow_registry import workflow",
                "",
                '@workflow(name="workspace-flow", description="workspace scoped")',
                "async def run(ctx, args):",
                "    return None",
            ]
        ),
        encoding="utf-8",
    )
    unrelated = tmp_path / "unrelated"
    unrelated.mkdir()
    monkeypatch.chdir(unrelated)
    monkeypatch.setenv("OPENCOLLAB_WORKFLOWS_DIR", "custom-workflows")

    registry = workflow_cli.load_registry(str(project))

    assert registry.get("workspace-flow").description == "workspace scoped"

def test_workflow_run_prints_event_and_result_markup_literally(monkeypatch):
    @workflow(name="literal", description="returns bracketed data")
    async def literal(ctx, args):
        return None

    reg = Registry()
    reg.register(literal.__workflow_spec__)
    monkeypatch.setattr(workflow_cli, "load_registry", lambda _workspace=".": reg)
    monkeypatch.setattr(workflow_cli, "missing_api_key_for", lambda *a, **k: False)

    async def fake_run_workflow(_spec, _args, **kwargs):
        await kwargs["event_sink"].emit(
            SimpleNamespace(kind="log", message="[x] [link=unterminated")
        )
        return SimpleNamespace(
            output=kwargs["format_output"]({"values": ["[bold]literal[/bold]", "[x]"]}), stop_reason=None,
        )

    monkeypatch.setattr(workflow_cli, "run_workflow", fake_run_workflow)

    result = runner.invoke(
        workflow_cli.app,
        ["run", "literal", "--args", "{}", "--budget", "50000", "--no-save"],
    )

    assert result.exit_code == 0
    assert "-- [x] [link=unterminated" in result.stdout
    json_start = result.stdout.rfind("\n{") + 1
    assert json.loads(result.stdout[json_start:]) == {
        "values": ["[bold]literal[/bold]", "[x]"],
    }

def test_workflow_run_help_distinguishes_concurrency_caps():
    result = runner.invoke(workflow_cli.app, ["run", "--help"])
    without_ansi = re.sub(r"\x1b\[[0-?]*[ -/]*[@-~]", "", result.stdout)
    normalized = " ".join(without_ansi.replace("│", " ").split())

    assert result.exit_code == 0
    assert "Max concurrent agent sessions" in normalized
    assert "Max active parallel/pipeline units" in normalized
    assert "defaults to --concurrency" in normalized

def test_workflow_run_default_budget_raised_to_1m(monkeypatch):
    """With no --budget, run_cmd raises the workflow default to 1M.

    Workflows fan out many one-shot sessions (mirroring main.py's spawn-aware
    default), so the config fallback budget is lifted to at least 1M and that
    raised value reaches the context: ``--budget`` is None, so run_workflow falls
    back to ``cfg['budget']``.
    """

    @workflow(name="echo", description="echoes its args")
    async def echo(ctx, args):
        return {"ok": True}

    reg = Registry()
    reg.register(echo.__workflow_spec__)
    monkeypatch.setattr(workflow_cli, "load_registry", lambda _workspace=".": reg)
    monkeypatch.setattr(workflow_cli, "missing_api_key_for", lambda *a, **k: False)
    # A small config fallback budget so the 1M floor is the value that wins.
    monkeypatch.setattr(
        workflow_cli,
        "resolve_config",
        lambda *a, **k: {
            "model": "m",
            "provider": "anthropic",
            "api_key": "k",
            "base_url": None,
            "budget": 200_000,
        },
    )

    captured: dict[str, Any] = {}

    async def fake_run_workflow(spec_or_fn, args, *, cfg, budget=None, **kwargs):
        captured["cfg_budget"] = cfg["budget"]
        captured["budget_arg"] = budget
        return SimpleNamespace(output=kwargs["format_output"](await spec_or_fn.fn(object(), args)), stop_reason=None)

    monkeypatch.setattr(workflow_cli, "run_workflow", fake_run_workflow)

    result = runner.invoke(workflow_cli.app, ["run", "echo", "--args", "{}"])

    assert result.exit_code == 0
    # With --budget omitted, the raised config fallback supplies the effective budget.
    assert captured["budget_arg"] is None
    assert captured["cfg_budget"] == 1_000_000

def test_workflow_run_explicit_budget_not_raised(monkeypatch):
    """An explicit --budget below 1M is honored verbatim, not floored up."""

    @workflow(name="echo", description="echoes its args")
    async def echo(ctx, args):
        return {"ok": True}

    reg = Registry()
    reg.register(echo.__workflow_spec__)
    monkeypatch.setattr(workflow_cli, "load_registry", lambda _workspace=".": reg)
    monkeypatch.setattr(workflow_cli, "missing_api_key_for", lambda *a, **k: False)

    captured: dict[str, Any] = {}

    async def fake_run_workflow(spec_or_fn, args, *, cfg, budget=None, **kwargs):
        captured["cfg_budget"] = cfg["budget"]
        captured["budget_arg"] = budget
        return SimpleNamespace(output=kwargs["format_output"](await spec_or_fn.fn(object(), args)), stop_reason=None)

    monkeypatch.setattr(workflow_cli, "run_workflow", fake_run_workflow)

    result = runner.invoke(workflow_cli.app, ["run", "echo", "--args", "{}", "--budget", "12345"])

    assert result.exit_code == 0
    # An explicit budget bypasses the default floor.
    assert captured["budget_arg"] == 12345
    assert captured["cfg_budget"] == 12345

def test_workflow_run_unknown_name_exits_nonzero(monkeypatch):
    monkeypatch.setattr(workflow_cli, "load_registry", lambda _workspace=".": _stub_registry())

    result = runner.invoke(workflow_cli.app, ["run", "nope", "--args", "{}"])

    assert result.exit_code != 0

@pytest.mark.parametrize("args", ["{not-json", '{"samples":[NaN]}', '{"samples":[1e309]}'])
def test_workflow_run_invalid_json_args_exits_nonzero(monkeypatch, args):
    monkeypatch.setattr(workflow_cli, "load_registry", lambda _workspace=".": _stub_registry())

    result = runner.invoke(workflow_cli.app, ["run", "alpha", "--args", args])

    assert result.exit_code == 1
    assert "Invalid --args JSON" in result.output

@pytest.mark.parametrize("save", [False, True], ids=["no-save", "save"])
def test_workflow_run_reports_nonfinite_output(tmp_path, monkeypatch, save):
    completed = tmp_path / "completed.txt"

    @workflow(name="report", description="returns a measurement")
    async def report(_ctx, _args):
        completed.write_text("finished")
        return {"samples": [float("nan")]}

    registry = Registry()
    registry.register(report.__workflow_spec__)
    monkeypatch.setattr(workflow_cli, "load_registry", lambda _workspace=".": registry)
    monkeypatch.setattr(workflow_cli, "missing_api_key_for", lambda *a, **k: False)

    result = runner.invoke(workflow_cli.app, [
        "run", "report", "--workspace", str(tmp_path), "--save" if save else "--no-save", "--no-trace",
    ])

    assert completed.read_text() == "finished"
    assert result.exit_code == 1
    assert "Could not serialize workflow result as JSON" in result.stderr
    assert '"samples"' not in result.stdout
    manifests = list((tmp_path / ".opencollab/sessions").glob("*/workflow.json"))
    assert len(manifests) == int(save)
    if save:
        manifest = json.loads(manifests[0].read_text())
        assert manifest["status"] == "failed"
        assert manifest["reason"] == "output_format_failed"
        assert manifest["evidence_complete"] is True


@pytest.mark.parametrize("save", [False, True], ids=["no-save", "save"])
def test_workflow_formatting_can_load_sibling_module(tmp_path, monkeypatch, save):
    workflows = tmp_path / "workflows"
    workflows.mkdir()
    (workflows / "_format.py").write_text(
        'def inventory_summary():\n    return "Inventory has 42 items."\n', encoding="utf-8",
    )
    (workflows / "inventory.py").write_text(
        "from opencollab import workflow\n\n"
        "class InventoryReport:\n"
        "    def __str__(self):\n"
        "        from ._format import inventory_summary\n"
        "        return inventory_summary()\n\n"
        "@workflow\n"
        "async def inventory(ctx, args):\n"
        '    return {"summary": InventoryReport()}\n',
        encoding="utf-8",
    )
    monkeypatch.setenv("OPENCOLLAB_WORKFLOWS_DIR", "workflows")
    before = {name for name in sys.modules if name.startswith("_opencollab_workflow_")}

    result = runner.invoke(workflow_cli.app, [
        "run", "inventory", "--workspace", str(tmp_path), "--provider", "openai",
        "--api-key", tmp_path.name, "--save" if save else "--no-save", "--no-trace",
    ])

    assert result.exit_code == 0, (result.stdout, result.exception)
    assert json.loads(_last_json_block(result.stdout)) == {"summary": "Inventory has 42 items."}
    assert {name for name in sys.modules if name.startswith("_opencollab_workflow_")} == before
    if save:
        manifest, = (tmp_path / ".opencollab/sessions").glob("*/workflow.json")
        assert json.loads(manifest.read_text())["status"] == "completed"


def test_workflow_run_saves_deep_json_inputs(tmp_path):
    workflows = tmp_path / "workflows"
    workflows.mkdir()
    (workflows / "summarize.py").write_text(
        "from opencollab import workflow\n\n"
        "@workflow\n"
        "async def summarize(ctx, args):\n"
        "    current = args.pop('tree')\n"
        "    depth = 0\n"
        "    while isinstance(current, list):\n"
        "        current, = current\n"
        "        depth += 1\n"
        "    return {'depth': depth, 'leaf': current}\n",
        encoding="utf-8",
    )
    depth = 520
    arguments = '{"tree":' + "[" * depth + '"shipment"' + "]" * depth + "}"

    result = runner.invoke(workflow_cli.app, [
        "run", "summarize", "--workspace", str(tmp_path), "--args", arguments,
        "--provider", "openai", "--api-key", "offline-unused", "--save", "--no-trace",
    ])

    assert result.exit_code == 0, (result.stdout, result.exception)
    assert json.loads(_last_json_block(result.stdout)) == {"depth": depth, "leaf": "shipment"}
    path, = (tmp_path / ".opencollab/sessions").glob("*/workflow.json")
    manifest = json.loads(path.read_text(encoding="utf-8"))
    assert manifest["status"] == "completed"
    assert manifest["evidence_complete"] is True
    recorded = manifest["args"]["tree"]
    for _ in range(depth):
        recorded, = recorded
    assert recorded == "shipment"

def _last_json_block(text: str) -> str:
    """Extract the trailing JSON object/array printed by the run command.

    The result is printed as a JSON block at the end of stdout; progress lines
    precede it. Find the last line that begins a JSON value.
    """
    stripped = text.strip()
    candidates = [i for i in (stripped.find("{"), stripped.find("[")) if i != -1]
    start = min(candidates)
    return stripped[start:]
