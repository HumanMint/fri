"""Eval outcomes and graders: synthetic runs and fakes only, no model call."""

import asyncio
import json
from importlib import import_module
from types import SimpleNamespace
from unittest.mock import patch

import httpx
import pytest

from fri import fri_eval
from fri.evals import baselines as b
from fri.fri_chat import ChatResult


def test_every_suites_case_list_builds():
    for module, function in b.SUITES.values():
        assert function is None or getattr(import_module('fri.' + module), function)()
    assert fri_eval.image_cases() and fri_eval.link_cases()


def controller_for(status, posted, stored):
    def controller(request):
        if request.url.path == '/status':
            return httpx.Response(200, json={'chat_model': 'gpt-6.1-sol', 'chat_effort': 'high', 'provider': 'chatgpt', **status})
        if request.url.path == '/agent/state':
            return httpx.Response(200, json={'config': {'voice_notes': ''}})
        assert request.url.path == '/chat/usage/report'
        posted.append(json.loads(request.content))
        return httpx.Response(200, json={'ok': True, **({'metadata_stored': True} if stored else {})})
    return controller


def run_main(monkeypatch, tmp_path, respond=None, suite='sass', status=None, analyzer=None, key='fictional-key',
             chat=None, stored=True, **options):
    """One offline fri_eval.main: its outcomes, its exit text and the receipts it posted. `stored`: they are acknowledged."""
    chat = chat or SimpleNamespace(force_provider=None, claude_chat_model='', respond=respond)
    client_type, posted = httpx.AsyncClient, []
    transport = httpx.MockTransport(controller_for(status or {}, posted, stored))
    monkeypatch.setenv('GENE_CONTROLLER_URL', 'http://fictional-controller.test')
    monkeypatch.setenv('GENE_FRI_TOKEN', 'fictional-token')
    monkeypatch.setenv('FRI_DATA', str(tmp_path))
    monkeypatch.setattr(fri_eval, 'claude_key', lambda: key)
    if analyzer:
        monkeypatch.setattr(fri_eval, 'analyze', analyzer)
    exit_text, judged, outcomes = None, {}, b.outcomes
    with patch.object(b, 'outcomes', lambda *args: judged.update(outcomes(*args)) or judged), patch.object(
            fri_eval, 'Chat', return_value=chat), patch.object(
            httpx, 'AsyncClient',
            side_effect=lambda **kw: client_type(**{'transport': transport, **kw})):
        try:
            asyncio.run(fri_eval.main(suite, **options))
        except SystemExit as stopped:
            exit_text = str(stopped.code)
    return judged, exit_text, posted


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


def test_stdout_rows_keep_their_keys_in_order(monkeypatch, tmp_path, capsys):
    cases, exit_text, _ = run_main(monkeypatch, tmp_path, good_reply, suite='pronouns')
    rows = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert rows and all(list(row) == PRINTED for row in rows)  # No new key, none reordered.
    assert exit_text is None and cases == {row['case']: {'outcome': 'pass'} for row in rows}


def test_a_failed_grader_is_unresolved_and_the_exit_lists_both(monkeypatch, tmp_path):
    graded = []

    async def analyzer(*args, **kwargs):
        graded.append(1)
        # The first graded case fails honestly; the second's grader is down.
        return ({'verdict': 'fail', 'reason': 'x'}, {}, 'completed') if len(graded) == 1 else ({}, {}, 'failed')
    cases, exit_text, _ = run_main(monkeypatch, tmp_path, good_reply, analyzer=analyzer)
    failed = [n for n, c in cases.items() if c['outcome'] == 'fail']
    unresolved = [n for n, c in cases.items() if c['outcome'] == 'unresolved']
    assert len([n for n in failed if n.endswith(':grade')]) == 1 and len(unresolved) == len(graded) - 1 > 5
    assert all(cases[n]['reason'] == 'grader_failed' and n.endswith(':grade') for n in unresolved)
    listed_failed, listed_unresolved = exit_text.removeprefix('Evaluation failed: ').split('; unresolved: ')
    assert (set(listed_failed.split(', ')), set(listed_unresolved.split(', '))) == (set(failed), set(unresolved))


def test_a_judged_suite_marks_its_case_unresolved_when_the_judge_fails(monkeypatch, tmp_path):
    monkeypatch.setattr('fri.fri_request_eval.analyze', verdict_of('pass', 'failed'))

    async def reply(text, context):
        return ChatResult(status='completed', reply='sure.', provider='chatgpt', model='gpt-6.1-sol')
    cases, exit_text, _ = run_main(monkeypatch, tmp_path, reply, suite='requests')
    assert {c['outcome'] for c in cases.values()} == {'unresolved'}
    assert 'Evaluation failed' not in exit_text


def test_a_reply_from_another_model_is_unresolved(monkeypatch, tmp_path):

    async def reply(text, context):
        return ChatResult(status='completed', reply='sure.', provider='claude', model='claude-opus-4-8')
    cases, exit_text, _ = run_main(monkeypatch, tmp_path, reply, suite='pronouns', status={'provider': 'claude'})
    assert {(c['outcome'], c['reason']) for c in cases.values()} == {('unresolved', 'responder_mismatch')}
    assert exit_text.startswith('Evaluation unresolved: ')


@pytest.mark.parametrize('status,options', [
    ({'provider': 'claude'}, {}),  # The default route.
    ({'chat_model': 'gpt-6.1-terra'}, {'provider': 'claude', 'claude_model': 'claude-opus-5-6'})])  # The flags.
def test_a_reply_from_the_configured_claude_model_is_no_mismatch(monkeypatch, tmp_path, status, options):

    async def reply(text, context):
        return ChatResult(status='completed', reply='sure.', provider='claude', model='claude-opus-5-6')
    cases, _, _ = run_main(monkeypatch, tmp_path, reply, suite='pronouns', status=status, **options)
    assert cases and not [name for name, case in cases.items() if case.get('reason') == 'responder_mismatch']


def test_the_grader_option_reaches_the_judge(monkeypatch, tmp_path):
    analyzer = verdict_of('pass')
    grader = {'provider': 'claude', 'model': 'claude-sonnet-5-5', 'effort': 'medium'}
    run_main(monkeypatch, tmp_path, good_reply, analyzer=analyzer, grader=grader)
    assert {(m, e, k['provider'], k['provider_config']['claude_chat_model'])
            for m, e, k in analyzer.calls} == {('claude-sonnet-5-5', 'medium', 'claude', 'claude-sonnet-5-5')}
    # Defaults: the plan at the controller's model, as before.
    analyzer = verdict_of('pass')
    run_main(monkeypatch, tmp_path, good_reply, analyzer=analyzer)
    assert {(m, e, k['provider']) for m, e, k in analyzer.calls} == {('gpt-6.1-sol', 'high', 'chatgpt')}
    assert all('provider_config' not in k for _, _, k in analyzer.calls)


def test_a_claude_grader_needs_a_key(monkeypatch, tmp_path):
    _, exit_text, _ = run_main(monkeypatch, tmp_path, good_reply, key=None, grader={'provider': 'claude'})
    assert exit_text == 'No Claude key file (FRI_ANTHROPIC_KEY_FILE) for the Claude grader'
