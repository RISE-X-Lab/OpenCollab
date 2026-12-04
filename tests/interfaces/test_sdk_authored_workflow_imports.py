from __future__ import annotations

import json
import os
import py_compile
import sys
from pathlib import Path

import pytest

from opencollab import OpenCollab
from tests.support.paths import REPO_ROOT
from tests.support.provider_sdk_http import completion_http_response, http_response, install_sdk_transport


def _write_inventory_workflow(workspace, import_style, units):
    directory = workspace / "workflows"
    reports = directory / "_inventory" / "reports"
    reports.mkdir(parents=True)
    (reports.parent / "__init__.py").touch()
    (reports / "totals.py").write_text(
        "from ..measure import UNITS_PER_BOX\n\n"
        "def total(count):\n    return count * UNITS_PER_BOX\n",
    )
    (directory / "label.txt").write_text(workspace.name)
    project_setup = (
        "from project_measure import UNITS_PER_BOX\n\n"
        "def total(count):\n    return count * UNITS_PER_BOX"
    )
    setup = {
        "relative": "from ._inventory.reports.totals import total",
        "absolute": "from _inventory.reports.totals import total",
        "missing": "from _inventory.reports.missing import total",
        "entry": "def total(count):\n    return count * UNITS_PER_BOX",
        "workspace": project_setup,
        "src": project_setup,
        "added-path": (
            "import sys\n"
            "sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'plans' / 'utilities'))\n"
            + project_setup
        ),
    }[import_style]
    label = (
        "files(__package__).joinpath('label.txt').read_text()"
        if import_style == "relative" else repr(workspace.name)
    )
    entry = directory / "report.py"
    entry_source = (
        "from importlib.resources import files\n"
        "from pathlib import Path\n"
        "from opencollab import workflow\n"
        f"{setup}\n\n"
        '@workflow(name="inventory-report")\n'
        "async def make_report(ctx, args):\n"
        "    count = total(args['count'])\n"
        "    Path(ctx.workspace_root, 'report.txt').write_text(f'Inventory total {count}.\\n')\n"
        "    summary = await ctx.agent('Summarize the inventory.', tools=[])\n"
        f"    return {{'summary': summary, 'total': count, 'label': {label}}}\n"
    )
    target = reports.parent / "measure.py"
    if import_style in {"workspace", "src", "added-path"}:
        import_root = {"workspace": ".", "src": "src", "added-path": "plans/utilities"}[import_style]
        target = workspace / import_root / "project_measure.py"
        target.parent.mkdir(parents=True, exist_ok=True)
    elif import_style == "entry":
        target = entry
    suffix = entry_source if target == entry else ""
    if target != entry:
        entry.write_text(entry_source)
    target.write_text(f"UNITS_PER_BOX = {units + 1}\n" + suffix)
    return target, suffix


def _edit_source_in_cache_second(source, suffix, stats, units):
    source.write_text(f"UNITS_PER_BOX = {units}\n" + suffix)
    os.utime(source, ns=(stats.st_atime_ns, stats.st_mtime_ns // 1_000_000_000 * 1_000_000_000 + 999_000_000))
    edited = source.stat()
    assert edited.st_size == stats.st_size
    assert int(edited.st_mtime) == int(stats.st_mtime)


@pytest.mark.parametrize("import_style", ["relative", "absolute", "missing", "entry", "workspace", "src", "added-path"])
async def test_team_can_launch_workflow_with_sibling_module(tmp_path, monkeypatch, import_style):
    team = tmp_path / "team.yaml"
    team.write_text(
        "entry: reporter\nroles:\n  reporter:\n    prompt: Collect the inventory report.\n"
        "    tools: [bash, manage_workflow]\n",
    )
    monkeypatch.delenv("OPENCOLLAB_WORKFLOWS_DIR", raising=False)
    monkeypatch.delenv("OPENCOLLAB_UNBOUNDED_LIMITS", raising=False)
    monkeypatch.setenv("OPENCOLLAB_API_USAGE_LOG", "")
    monkeypatch.setenv("OPENCOLLAB_BUDGET_NUDGE_MODE", "off")
    monkeypatch.setenv("OPENCOLLAB_WRITE_NUDGE_MODE", "off")
    monkeypatch.setenv("PYTHONPATH", str(REPO_ROOT))
    summaries = []
    results = []

    def respond(request):
        messages = json.loads(request.content)["messages"]
        if any(
            "Summarize the inventory." in json.dumps(message["content"])
            for message in messages if message["role"] == "user"
        ):
            summaries.append("Inventory confirmed.")
            return completion_http_response(request, text=summaries[-1])
        replies = [message for message in messages if message["role"] == "tool"]
        if len(replies) == 2:
            results.append(json.loads(replies[-1]["content"]))
            return completion_http_response(request, text="Collected the workflow outcome.")
        if not replies:
            arguments = {
                "action": "launch", "source": "workflows/report.py", "entry": "make_report",
                "args": {"count": 6}, "python": sys.executable, "budget": 10_000,
            }
        else:
            child = json.loads(replies[-1]["content"])
            arguments = {"action": "wait", "id": child["id"]}
        response = completion_http_response(request).json()
        response["choices"][0]["finish_reason"] = "tool_calls"
        response["choices"][0]["message"].update(content=None, tool_calls=[{
            "id": f"workflow-{arguments['action']}", "type": "function", "function": {
                "name": "manage_workflow", "arguments": json.dumps(arguments),
            },
        }])
        return http_response(request, 200, json=response)

    install_sdk_transport(monkeypatch, "openai", respond)
    roots = [("north", 7), ("south", 11)] if import_style == "relative" else [("local", 7)]
    for name, units in roots:
        workspace = tmp_path / name
        source, suffix = _write_inventory_workflow(workspace, import_style, units)
        if import_style == "src":
            monkeypatch.setenv("PYTHONPATH", os.pathsep.join((str(REPO_ROOT), str(source.parent))))
        stats = source.stat()
        cache = Path(py_compile.compile(
            str(source), doraise=True, invalidation_mode=py_compile.PycInvalidationMode.TIMESTAMP,
        ))
        cache_bytes = cache.read_bytes()
        app = OpenCollab(
            workspace, model="offline-inventory", provider="openai",
            api_key=__name__, base_url="https://offline.invalid/v1",
            config={"llm_max_retries": 0, "max_output_tokens": 128},
        )
        report = workspace / "report.txt"
        revisions = [units] if import_style == "missing" else [units, units + 2]
        for revision, current_units in enumerate(revisions):
            _edit_source_in_cache_second(source, suffix, stats, current_units)
            expected = {"summary": "Inventory confirmed.", "total": current_units * 6, "label": name}
            if import_style == "relative" and revision == 0:
                direct = await app.workflow("inventory-report", {"count": 6}, trace=False, timeout=10)
                assert direct.output == expected and direct.tokens == 4, (direct, direct.agent_failures)
                report.unlink()
                summaries.clear()

            result = await app.team(
                "Collect the inventory report.", config=team, artifacts=tmp_path / f"{name}-artifacts-{revision}",
                trace=False, use_worktrees=False, allow_unisolated_shell=True, timeout=15,
            )
            assert result.ok and result.output == "Collected the workflow outcome."
            record = results.pop()
            saved = Path(record["artifacts"])
            assert json.loads((saved / "result.json").read_text()) == record
            assert cache.read_bytes() == cache_bytes
            if import_style == "missing":
                assert record["status"] == "failed"
                reason = "ModuleNotFoundError: No module named '_inventory.reports.missing'"
                assert record["result"]["reason"] == reason
                assert not report.exists() and not summaries
                assert result.tokens == 12
                continue

            assert record["status"] == "completed", record
            assert record["result"]["output"] == expected
            assert report.read_text() == f"Inventory total {current_units * 6}.\n"
            assert summaries == ["Inventory confirmed."]
            summaries.clear()
            assert result.tokens == 16
            manifest = json.loads((saved / "workflow.json").read_text())
            assert manifest["status"] == "completed"
            assert manifest["tokens_spent"] == 4
