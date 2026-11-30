from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

from opencollab import OpenCollab
from opencollab.application.scheduler import Scheduler
from tests.support.provider_sdk_http import completion_http_response, http_response, install_sdk_transport
from tests.support.worktree_delivery_support import git, make_repo


@pytest.mark.parametrize('lines', [2, 300], ids=['small', 'large'])
async def test_isolated_stopped_team_releases_checkout_after_saving_full_patch(tmp_path, monkeypatch, lines):
    source = make_repo(tmp_path / 'source')
    artifacts = tmp_path / 'artifacts'
    config = tmp_path / 'team.yaml'
    config.write_text('entry: lead\nroles:\n  lead:\n    prompt: Produce a local report.\n    tools: [file_write]\n')
    monkeypatch.setenv('OPENCOLLAB_API_USAGE_LOG', str(tmp_path / 'usage.jsonl'))
    monkeypatch.setenv('OPENCOLLAB_BUDGET_NUDGE_MODE', 'off')
    monkeypatch.setenv('OPENCOLLAB_WRITE_NUDGE_MODE', 'off')
    monkeypatch.delenv('OPENCOLLAB_WORKFLOWS_DIR', raising=False)
    solution = '# Actual draft report output, retained in full.\n' * lines + 'print(42)\n'
    requests = []
    captures = []
    append_worktree_diff = Scheduler._append_worktree_diff

    async def observe(scheduler, env, result, **kwargs):
        captures.append((env, Path(env.workspace)))
        return await append_worktree_diff(scheduler, env, result, **kwargs)

    monkeypatch.setattr(Scheduler, '_append_worktree_diff', observe)

    def respond(request):
        requests.append(request)
        payload = completion_http_response(request).json()
        choice = payload['choices'][0]
        choice['finish_reason'] = 'tool_calls'
        choice['message'].update(content=None, tool_calls=[{
            'id': 'save-report', 'type': 'function', 'function': {
                'name': 'file_write', 'arguments': json.dumps({
                    'path': 'report.py', 'mode': 'create', 'content': solution,
                }),
            },
        }])
        return http_response(request, 200, json=payload)

    install_sdk_transport(monkeypatch, 'openai', respond)
    client = OpenCollab(
        source, provider='openai', model='report-fixture', api_key=tmp_path.name,
        base_url='https://fixture.invalid/v1',
        config={'llm_max_retries': 0, 'wire_protocol': 'chat_completions', 'llm_stream_chat': False},
    )
    try:
        result = await client.team(
            'Write the report.', config=config, artifacts=artifacts,
            trace=False, isolation='worktree', run_id='partial-report', budget=20_000, max_steps=1, timeout=8,
        )
        assert len(requests) == 1
        assert (result.status, result.reason, result.tokens) == ('stopped', 'step limit reached: 1 steps', 4)
        (_, checkout), = captures
        patch = Path(result.metrics['entry_patch'])
        diff = patch.read_text()
        snapshot = client.read_session_snapshot(next(artifacts.glob('agent_0_*.json')))
        manifest = json.loads((artifacts / 'team.json').read_text())
        assert manifest['run_id'] == snapshot['run_id'] == result.metrics['run_id'] == 'partial-report'
        assert snapshot['session_state']['used_tokens'] == result.tokens
        assert manifest['agents'][0]['phase'] == snapshot['session_state']['phase'] == 'stopped'
        assert not (source / 'report.py').exists()
        subprocess.run(['git', '-C', str(source), 'apply', str(patch)], check=True, capture_output=True)
        assert (source / 'report.py').read_text() == solution
        executed = subprocess.run([sys.executable, str(source / 'report.py')],
                                  check=True, capture_output=True, text=True)
        assert executed.stdout == '42\n'
        print(f'{lines=} diff_chars={len(diff)} status={result.status!r} tokens={result.tokens} '
              f'checkout_exists={checkout.exists()} execution_quiesced={result.metrics["execution_quiesced"]}')
        assert result.metrics['execution_quiesced'] is True
        assert not checkout.exists()
        assert git(source, 'worktree', 'list', '--porcelain').count('worktree ') == 1
    finally:
        for env, checkout in captures:
            if checkout.exists():
                await env.get_diff()
                await env.cleanup()
