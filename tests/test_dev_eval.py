"""Dev eval mode (F-8) and the release path it must leave alone. Fake transports and fake key files only: no paid
call, no host, no real key."""

import asyncio
import json
import os
import re
from types import SimpleNamespace
from unittest.mock import patch

import httpx
import pytest

from fri import fri_eval
from fri.fri_chat import Chat

GOLDEN = os.path.join(os.path.dirname(__file__), 'fixtures', 'eval_release_golden.json')
STATUS = {'chat_model': 'gpt-6.1-sol', 'chat_effort': 'high'}


def plan_reply(request):
    """A scripted ChatGPT-plan response: a plain reply, or a passing verdict for a grader request."""
    payload = json.loads(request.content)
    internal = payload['text']['format']['name'] == 'fri_internal'
    body = ({'verdict': 'pass', 'reason': 'fine'} if internal else
            {'response_kind': 'reply', 'allow_closing': False, 'reaction': None, 'reply': 'ok then',
             'request_draft': None, 'notes': [], 'action': None})
    event = {'type': 'response.completed', 'response': {
        'output': [{'type': 'message', 'content': [{'type': 'output_text', 'text': json.dumps(body)}]}],
        'usage': {'input_tokens': 10, 'output_tokens': 5, 'input_tokens_details': {'cached_tokens': 0},
                  'output_tokens_details': {'reasoning_tokens': 0}}}}
    return httpx.Response(200, text='data: ' + json.dumps(event) + '\n\n', headers={'content-type': 'text/event-stream'})


def release_run(tmp_path, monkeypatch, capsys, suite, record=None):
    """The release path as the 4am run drives it, on fake transports: what it printed, exited with, sent and wrote."""
    sent = {'plan': [], 'controller': []}

    def controller(request):
        if request.url.path == '/status':
            return httpx.Response(200, json=STATUS)
        if request.url.path == '/agent/state':
            return httpx.Response(200, json={'config': {'voice_notes': ''}})
        sent['controller'].append({'method': request.method, 'path': request.url.path,
                                   'body': json.loads(request.content or b'null')})
        return httpx.Response(200, json={'ok': True, 'metadata_stored': True})

    def plan(request):
        sent['plan'].append(json.loads(request.content))
        return plan_reply(request)
    client_type = httpx.AsyncClient
    monkeypatch.setenv('GENE_CONTROLLER_URL', 'http://fictional-controller.test')
    monkeypatch.setenv('GENE_FRI_TOKEN', 'fictional-token')
    monkeypatch.setenv('FRI_DATA', str(tmp_path))
    stub = SimpleNamespace(access_token=lambda: 'fictional-plan-token')
    with patch.object(fri_eval, 'Subscription', return_value=stub), patch.object(
            fri_eval, 'Chat', side_effect=lambda subscription: Chat(subscription, httpx.MockTransport(plan))), \
            patch.object(fri_eval, 'httpx', SimpleNamespace(
                AsyncClient=lambda **kw: client_type(transport=httpx.MockTransport(controller), **kw))):
        try:
            asyncio.run(fri_eval.main(suite, record=record))
            exit_code = None
        except SystemExit as stopped:
            exit_code = str(stopped.code)
    out = capsys.readouterr()
    lines = [json.loads(line) for line in out.out.splitlines()]
    for line in lines:
        line['elapsed_ms'] = 0
    for call in sent['controller']:
        call['body'] = json.loads(re.sub(r'[0-9a-f]{32}', '<id>', json.dumps(call['body'])))
    return {'stdout': lines, 'stderr': out.err, 'exit': exit_code, **sent}


def normalized_record(path):
    run = json.loads(path.read_text())
    for name in ('run_id', 'at', 'key_id'):
        run[name] = '<' + name + '>'
    run['key']['evaluator'] = '<evaluator>'  # A digest of the eval modules' own source.
    for case in run['cases'].values():
        case['elapsed_ms'] = 0
    return run


def release_snapshot(tmp_path, monkeypatch, capsys):
    snapshot = {}
    for suite in ('pronouns', 'sass'):
        record = tmp_path / (suite + '.json')
        snapshot[suite] = release_run(tmp_path, monkeypatch, capsys, suite, str(record))
        snapshot[suite]['record'] = normalized_record(record)
    return snapshot


def test_the_release_path_is_unchanged_by_dev_mode(tmp_path, monkeypatch, capsys):
    """Golden captured from the base commit: stdout lines, exit text, plan requests, controller posts and records."""
    snapshot = json.loads(json.dumps(release_snapshot(tmp_path, monkeypatch, capsys)))
    if os.environ.get('FRI_WRITE_GOLDEN'):
        with open(GOLDEN, 'w') as out:
            json.dump(snapshot, out, indent=1, sort_keys=True)
            out.write('\n')
    with open(GOLDEN) as golden:
        assert snapshot == json.load(golden)


@pytest.fixture(autouse=True)
def no_ambient_controller(monkeypatch):
    for name in ('GENE_CONTROLLER_URL', 'GENE_FRI_TOKEN', 'FRI_DEV_LEDGER', 'FRI_ANTHROPIC_KEY_FILE'):
        monkeypatch.delenv(name, raising=False)
