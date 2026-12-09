"""Keyed eval baselines (I-12): synthetic runs and fakes only, no model call."""

import asyncio
import json
import subprocess
import sys
from types import SimpleNamespace
from unittest.mock import patch

import httpx
import pytest

from fri import fri_eval
from fri.evals import baselines as b
from fri.fri_chat import ChatResult

PLAN = {'provider': 'chatgpt', 'model': 'gpt-6.1-sol', 'effort': 'high'}
OPUS = {'provider': 'claude', 'model': 'claude-opus-5-5', 'effort': 'high'}
# --- fixtures and key ------------------------------------------------------------------------------------

def test_fixtures_are_plain_data_with_tuples_as_lists():
    cases = b.fixtures('controls')
    assert json.loads(json.dumps(cases)) == cases
    memes = next(c for c in fri_eval.control_cases() if c['name'] == 'memes_above_reads_first')
    assert isinstance(memes['expected_arguments']['channel_id'], tuple)
    assert next(c for c in cases if c['name'] == memes['name'])['expected_arguments']['channel_id'] == ['555', '', None]


@pytest.mark.parametrize('suite', ['continuity', 'stills', 'image-sharing'])
def test_suites_built_inside_evaluate_fall_back_to_a_source_digest(suite):
    [only] = b.fixtures(suite)
    assert list(only) == ['source'] and len(only['source']) == 64


def test_every_suite_has_fixtures():
    for suite in b.SUITES:
        assert b.fixtures(suite)
    with pytest.raises(ValueError):
        b.fixtures('nonsense')


def test_key_shape_and_id():
    value = b.key('sass', PLAN, PLAN)
    assert set(value) == {'suite', 'evaluator', 'fixtures', 'responder', 'grader'}
    assert value['fixtures'] == b.canonical_digest(b.fixtures('sass'))
    assert b.key_id(value) == b.canonical_digest(value)[:16]
    assert b.canonical(value) == json.dumps(value, sort_keys=True, separators=(',', ':'))
    assert b.key('sass', PLAN, None)['grader'] is None
    assert b.key_id(b.key('sass', PLAN, PLAN, bundle='abc')) != b.key_id(value)
    assert 'bundle' not in value and b.key('sass', PLAN, PLAN, 'abc')['bundle'] == 'abc'


def test_key_is_stable_across_processes():
    code = ("from fri.evals import baselines as b; "
            "print(b.key_id(b.key('sass', {'provider':'chatgpt','model':'gpt-6.1-sol','effort':'high'}, None)))")
    first, second = (subprocess.run([sys.executable, '-c', code], capture_output=True, text=True, check=True).stdout
                     for _ in range(2))
    assert first == second == b.key_id(b.key('sass', PLAN, None)) + '\n'


def controller_for(status):
    def controller(request):
        if request.url.path == '/status':
            return httpx.Response(200, json={'chat_model': 'gpt-6.1-sol', 'chat_effort': 'high', **status})
        if request.url.path == '/agent/state':
            return httpx.Response(200, json={'config': {'voice_notes': ''}})
        return httpx.Response(200, json={'ok': True, 'metadata_stored': True})
    return controller


def run_main(monkeypatch, tmp_path, respond, suite='sass', status=None, analyzer=None, key='fictional-key', **options):
    chat = SimpleNamespace(force_provider=None, claude_chat_model='', respond=respond)
    client_type = httpx.AsyncClient
    monkeypatch.setenv('GENE_CONTROLLER_URL', 'http://fictional-controller.test')
    monkeypatch.setenv('GENE_FRI_TOKEN', 'fictional-token')
    monkeypatch.setenv('FRI_DATA', str(tmp_path))
    monkeypatch.setenv('FRI_RELEASE_SHA', 'a' * 40)
    monkeypatch.setattr(fri_eval, 'claude_key', lambda: key)
    if analyzer:
        monkeypatch.setattr(fri_eval, 'analyze', analyzer)
    exit_text = None
    with patch.object(fri_eval, 'Chat', return_value=chat), patch.object(
            fri_eval.httpx, 'AsyncClient',
            side_effect=lambda **kw: client_type(transport=httpx.MockTransport(controller_for(status or {})), **kw)):
        try:
            asyncio.run(fri_eval.main(suite, **options))
        except SystemExit as stopped:
            exit_text = str(stopped.code)
    return chat, exit_text


async def good_reply(text, context):
    return ChatResult(status='completed', reply='sure.', provider='chatgpt', model='gpt-6.1-sol', elapsed_ms=7,
                      counters={'input_tokens': 10, 'output_tokens': 5}, cost_micros=3)


def verdict_of(value, status='completed'):
    async def analyzer(chat, instruction, data, model, effort, schema, **kwargs):
        analyzer.calls.append((model, effort, kwargs))
        return {'verdict': value, 'reason': 'synthetic'}, {}, status
    analyzer.calls = []
    return analyzer


PRINTED = ['case', 'expect', 'reply', 'action', 'draft', 'status', 'response_kind', 'reaction', 'allow_closing',
           'error', 'detail', 'counters', 'provider', 'elapsed_ms']


def test_record_has_the_i12_schema_and_stdout_is_unchanged(monkeypatch, tmp_path, capsys):
    path = tmp_path / 'run.json'
    run_main(monkeypatch, tmp_path, good_reply, suite='pronouns')
    plain = capsys.readouterr().out
    _, exit_text = run_main(monkeypatch, tmp_path, good_reply, suite='pronouns', record=str(path))
    assert capsys.readouterr().out == plain and exit_text is None
    rows = [json.loads(line) for line in plain.splitlines()]
    assert rows and all(list(row) == PRINTED for row in rows)  # No new key, none reordered.
    record = json.loads(path.read_text())
    assert {'record', 'key', 'key_id', 'run_id', 'at', 'fri_sha', 'cases'} <= set(record)
    assert record['record'] == 1 and record['fri_sha'] == 'a' * 40
    assert record['key'] == b.key('pronouns', PLAN, PLAN) and record['key_id'] == b.key_id(record['key'])
    assert set(record['cases']) == {row['case'] for row in rows}
    assert record['cases']['asked_pronouns'] == {'outcome': 'pass', 'elapsed_ms': 7, 'provider': 'chatgpt',
                                                 'model': 'gpt-6.1-sol', 'tokens': 15, 'cost_micros': 3}


def test_a_failed_grader_is_unresolved_and_the_exit_lists_both(monkeypatch, tmp_path):
    path = tmp_path / 'run.json'
    graded = []

    async def analyzer(*args, **kwargs):
        graded.append(1)
        # The first graded case fails honestly; the second's grader is down.
        return ({'verdict': 'fail', 'reason': 'x'}, {}, 'completed') if len(graded) == 1 else ({}, {}, 'failed')
    _, exit_text = run_main(monkeypatch, tmp_path, good_reply, analyzer=analyzer, record=str(path))
    cases = json.loads(path.read_text())['cases']
    failed = [n for n, c in cases.items() if c['outcome'] == 'fail']
    unresolved = [n for n, c in cases.items() if c['outcome'] == 'unresolved']
    assert len([n for n in failed if n.endswith(':grade')]) == 1 and len(unresolved) == len(graded) - 1 > 5
    assert all(cases[n]['reason'] == 'grader_failed' and n.endswith(':grade') for n in unresolved)
    listed_failed, listed_unresolved = exit_text.removeprefix('Evaluation failed: ').split('; unresolved: ')
    assert (set(listed_failed.split(', ')), set(listed_unresolved.split(', '))) == (set(failed), set(unresolved))


def test_a_failed_grader_alone_exits_nonzero_without_a_miss(monkeypatch, tmp_path):
    path = tmp_path / 'run.json'
    _, exit_text = run_main(monkeypatch, tmp_path, good_reply, analyzer=verdict_of('pass', 'failed'),
                            record=str(path))
    cases = json.loads(path.read_text())['cases']
    assert not [n for n, c in cases.items() if n.endswith(':grade') and c['outcome'] == 'fail']
    assert exit_text.startswith('Evaluation failed: ') and '; unresolved: ' in exit_text  # Replies that miss their own checks.


def test_a_judged_suite_marks_its_case_unresolved_when_the_judge_fails(monkeypatch, tmp_path):
    path = tmp_path / 'run.json'
    monkeypatch.setattr('fri.fri_request_eval.analyze', verdict_of('pass', 'failed'))

    async def reply(text, context):
        return ChatResult(status='completed', reply='sure.', provider='chatgpt', model='gpt-6.1-sol')
    _, exit_text = run_main(monkeypatch, tmp_path, reply, suite='requests', record=str(path))
    cases = json.loads(path.read_text())['cases']
    assert {c['outcome'] for c in cases.values()} == {'unresolved'}
    assert 'Evaluation failed' not in exit_text


def test_a_reply_from_another_model_is_unresolved(monkeypatch, tmp_path):
    path = tmp_path / 'run.json'

    async def reply(text, context):
        return ChatResult(status='completed', reply='sure.', provider='claude', model='claude-opus-4-8')
    _, exit_text = run_main(monkeypatch, tmp_path, reply, suite='pronouns', status={'provider': 'claude'},
                            record=str(path))
    record = json.loads(path.read_text())
    assert record['key']['responder'] == OPUS
    assert {(c['outcome'], c['reason']) for c in record['cases'].values()} == {('unresolved', 'responder_mismatch')}
    assert exit_text.startswith('Evaluation unresolved: ')


def test_the_grader_option_reaches_the_judge_and_the_key(monkeypatch, tmp_path):
    path = tmp_path / 'run.json'
    analyzer = verdict_of('pass')
    grader = {'provider': 'claude', 'model': 'claude-sonnet-5-5', 'effort': 'medium'}
    run_main(monkeypatch, tmp_path, good_reply, analyzer=analyzer, record=str(path), grader=grader)
    assert json.loads(path.read_text())['key']['grader'] == grader
    assert {(m, e, k['provider'], k['provider_config']['claude_chat_model'])
            for m, e, k in analyzer.calls} == {('claude-sonnet-5-5', 'medium', 'claude', 'claude-sonnet-5-5')}
    # Defaults: the plan at the controller's model, as before.
    analyzer = verdict_of('pass')
    run_main(monkeypatch, tmp_path, good_reply, analyzer=analyzer, record=str(path))
    assert json.loads(path.read_text())['key']['grader'] == PLAN
    assert {(m, e, k['provider']) for m, e, k in analyzer.calls} == {('gpt-6.1-sol', 'high', 'chatgpt')}
    assert all('provider_config' not in k for _, _, k in analyzer.calls)


def test_a_claude_grader_needs_a_key(monkeypatch, tmp_path):
    _, exit_text = run_main(monkeypatch, tmp_path, good_reply, key=None, grader={'provider': 'claude'})
    assert exit_text == 'No Claude key file (FRI_ANTHROPIC_KEY_FILE) for the Claude grader'


def test_cli_options_parse():
    args = fri_eval.arguments(['--suite', 'sass', '--record', 'r.json', '--grader-provider', 'claude',
                               '--grader-model', 'claude-opus-5-5', '--grader-effort', 'high'])
    assert (args.record, args.grader_provider, args.grader_model, args.grader_effort) == (
        'r.json', 'claude', 'claude-opus-5-5', 'high')
    assert fri_eval.arguments([]).record is None


def test_a_dated_snapshot_of_the_responder_is_the_same_model():
    responder = {'provider': 'claude', 'model': 'claude-opus-5-5', 'effort': 'high'}
    answers = {'same': 'claude-opus-5-5', 'dated': 'claude-opus-5-5-20261101', 'older': 'claude-opus-4-8',
               'other': 'claude-opus-5-5-mini'}
    entries = [({'name': name, 'passed': True}, SimpleNamespace(status='completed', provider='claude', model=model))
               for name, model in answers.items()]
    cases = b.outcomes(entries, responder, None)
    assert {n: c['outcome'] for n, c in cases.items()} == {
        'same': 'pass', 'dated': 'pass', 'older': 'unresolved', 'other': 'unresolved'}
