from __future__ import annotations

import json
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
    (reports.parent / "measure.py").write_text(f"UNITS_PER_BOX = {units}\n")
    (reports / "totals.py").write_text(
        "from ..measure import UNITS_PER_BOX\n\n"
        "def total(count):\n    return count * UNITS_PER_BOX\n",
    )
    (directory / "label.txt").write_text(workspace.name)
    module = {
        "relative": "._inventory.reports.totals",
        "absolute": "_inventory.reports.totals",
        "missing": "_inventory.reports.missing",
    }[import_style]
    label = (
        "files(__package__).joinpath('label.txt').read_text()"
        if import_style == "relative" else repr(workspace.name)
    )
    (directory / "report.py").write_text(
        "from importlib.resources import files\n"
        "from pathlib import Path\n"
        "from opencollab import workflow\n"
        f"from {module} import total\n\n"
        '@workflow(name="inventory-report")\n'
        "async def make_report(ctx, args):\n"
        "    count = total(args['count'])\n"
        "    Path(ctx.workspace_root, 'report.txt').write_text(f'Inventory total {count}.\\n')\n"
        "    summary = await ctx.agent('Summarize the inventory.', tools=[])\n"
        f"    return {{'summary': summary, 'total': count, 'label': {label}}}\n",
    )


@pytest.mark.parametrize("import_style", ["relative", "absolute", "missing"])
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
        _write_inventory_workflow(workspace, import_style, units)
        app = OpenCollab(
            workspace, model="offline-inventory", provider="openai",
            api_key=__name__, base_url="https://offline.invalid/v1",
            config={"llm_max_retries": 0, "max_output_tokens": 128},
        )
        report = workspace / "report.txt"
        expected = {"summary": "Inventory confirmed.", "total": units * 6, "label": name}
        if import_style == "relative":
            direct = await app.workflow("inventory-report", {"count": 6}, trace=False, timeout=10)
            assert direct.output == expected and direct.tokens == 4, (direct, direct.agent_failures)
            report.unlink()
            summaries.clear()

        result = await app.team(
            "Collect the inventory report.", config=team, artifacts=tmp_path / f"{name}-artifacts",
            trace=False, use_worktrees=False, allow_unisolated_shell=True, timeout=15,
        )
        assert result.ok and result.output == "Collected the workflow outcome."
        record = results.pop()
        saved = Path(record["artifacts"])
        assert json.loads((saved / "result.json").read_text()) == record
        if import_style == "missing":
            assert record["status"] == "failed"
            assert record["result"]["reason"] == "ModuleNotFoundError: No module named '_inventory.reports.missing'"
            assert not report.exists() and not summaries
            assert result.tokens == 12
            continue

        assert record["status"] == "completed", record
        assert record["result"]["output"] == expected
        assert report.read_text() == f"Inventory total {units * 6}.\n"
        assert summaries == ["Inventory confirmed."]
        summaries.clear()
        assert result.tokens == 16
        manifest = json.loads((saved / "workflow.json").read_text())
        assert manifest["status"] == "completed"
        assert manifest["tokens_spent"] == 4
