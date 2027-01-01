"""The optional OpenAI API key: it replaces the ChatGPT plan's sign-in for every call, the backup follows the Claude
model, its refusals reach the owner, and without it nothing changes. Offline: both providers are fakes."""

import asyncio
import contextlib
import json
import logging
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import anthropic
import discord
import httpx
import pytest
from test_claude_fallback import REPLY, FakeClaude, context, message, sse, status_error
from test_claude_fallback import claude as claude  # noqa: F401
from test_eval_baselines import run_main
from test_model_panel import panel
from test_reply_receipts import bot as bot  # noqa: F401

from fri import fri as runtime
from fri import fri_member_summary, fri_panel, fri_patch_notes, fri_reply_checks
from fri.fri_actions import Actions
from fri.fri_agent import Agent
from fri.fri_agent_model import STRING, analyze, obj
from fri.fri_chat import CUT_OFF, RATE_LIMITED, Chat, ChatResult
from fri.fri_errors import AuthorErased, ControllerUnavailable
from fri.fri_provider import BACKUPS, TIERS, cost_micros, route, save_receipt
from fri.fri_usage import claude_month_to_date
from fri.fri_web import lookup
from fri.state.api import ChatUsage

KEY = 'sk-synthetic-openai-key'
ASTRA, SOL, TERRA = 'gpt-6.3-astra', 'gpt-6.2-sol', 'gpt-6.1-terra'
CLAUDE, OPENAI = {'provider': 'claude'}, {'provider': 'chatgpt', 'model_provider': 'chatgpt'}
LIMITS = ['credit_balance_exhausted', 'organization_spend_limit_exceeded', 'project_spend_limit_exceeded',
          'api_key_spend_limit_exceeded', 'organization_usage_limit_exceeded', 'insufficient_quota']
PLAN_LIMIT = 'subscription_sharing_usage_limit_exceeded'
SOURCE = 'https://example.org/source'
CLIENTS = ['reply', 'background', 'web']
SCHEMA = obj({'answer': STRING})
USAGE = {'input_tokens': 1000, 'output_tokens': 100,
         'input_tokens_details': {'cached_tokens': 300, 'cache_write_tokens': 200}}


@pytest.fixture
def key(monkeypatch, tmp_path):
    path = tmp_path / 'openai-key'
    path.write_text(KEY + '\n')
    monkeypatch.setenv('FRI_OPENAI_KEY_FILE', str(path))
    return path


def no_plan():
    pytest.fail('The plan sign-in was used')


def failed(code):
    return 200, sse({'type': 'response.failed', 'response': {'status': 'failed', 'error': {'code': code}}})


def error_event(code):
    return 200, sse({'type': 'error', 'code': code, 'message': 'no'})


def nested_error(code):
    return 200, sse({'type': 'error', 'error': {'code': code, 'message': 'no'}})


def refusal(status, code='rate_limit_exceeded'):
    return status, json.dumps({'error': {'type': 'insufficient_quota', 'code': code, 'message': 'private body'}})


def answer(client, usage=USAGE, searches=({'type': 'search'},)):
    """What `client` takes as a finished answer."""
    text = {'reply': json.dumps(REPLY), 'background': '{"answer": "ok"}', 'web': 'Public answer.'}[client]
    output = [{'type': 'message', 'id': 'm', 'content': [{'type': 'output_text', 'text': text, 'annotations': [
        {'type': 'url_citation', 'url': SOURCE}]}]}]
    if client == 'web':
        output += [{'type': 'web_search_call', 'id': f's{number}', 'status': 'completed',
                    **({'action': action} if action else {})} for number, action in enumerate(searches)]
    return 200, sse({'type': 'response.completed', 'response': {'status': 'completed', 'usage': usage, 'output': output}})


def openai(*answers, token=no_plan):
    """A Chat and the requests its fake OpenAI got, answered in order, the last one again and again."""
    queue, sent = list(answers), []

    def handle(request):
        sent.append(request)
        status, body = queue.pop(0) if len(queue) > 1 else queue[0]
        return httpx.Response(status, stream=body) if isinstance(body, httpx.AsyncByteStream) else httpx.Response(status, text=body)
    return Chat(SimpleNamespace(access_token=token, refused=None), httpx.MockTransport(handle)), sent


def ask(client, chat, config=CLAUDE, *, ready=None, model=SOL, effort='high'):
    """One call through `client`: its result (the reply's, or value and status) and what was recorded per attempt."""
    seen = []

    def record(*attempt):
        seen.append(attempt)

    async def checked(provider=None):
        return True if ready is None else await ready()

    async def run():
        if client == 'reply':
            return await chat.respond('hi', context(model=model, effort=effort, fence={'record': record}, **config), ready=checked)
        options = {'provider_config': config, 'ready': checked, 'record': record}
        if client == 'background':
            return await analyze(chat, 'Check.', {}, model, effort, SCHEMA, **options)
        return await lookup(chat, 'What happened?', model, effort, **options)
    return asyncio.run(run()), seen


def body(request):
    return json.loads(request.content)


def limited():
    return status_error(anthropic.RateLimitError, 429)


# Sign-in.
@pytest.mark.parametrize('client', CLIENTS)
def test_a_backup_call_signs_in_with_the_key_and_never_the_plan(claude, key, client):  # noqa: F811
    FakeClaude.outcome = limited()
    chat, sent = openai(answer(client))
    result, seen = ask(client, chat)
    [request] = sent
    assert request.headers['authorization'] == 'Bearer ' + KEY
    assert (body(request)['model'], body(request)['reasoning']) == (ASTRA, {'effort': 'low'})
    assert (result.status if client == 'reply' else result[2]) == 'completed'
    assert [(a[0], a[1], a[2], a[4]) for a in seen] == [
        ('claude', 'claude-opus-5-6', 'high', 'rate_limited'), ('chatgpt', ASTRA, 'low', None)]
    assert seen[1][3].model == ASTRA


def test_the_key_is_read_for_every_call(claude, key):  # noqa: F811
    chat, sent = openai(answer('reply'))
    ask('reply', chat, OPENAI)
    key.write_text('sk-synthetic-second')
    ask('reply', chat, OPENAI)
    assert [request.headers['authorization'] for request in sent] == ['Bearer ' + KEY, 'Bearer sk-synthetic-second']


INTERNAL = {'run': '{"answer": "ok"}', 'owner settings': '{"answer": "other"}', 'web': None,
            'reply checks': '{"findings": []}', 'member summary': '{"summary": "likes tea"}'}


def internal(name, chat, monkeypatch, withdrawn=False):
    """One of Fri's own calls with OpenAI the owner's choice, its message taken back meanwhile if `withdrawn`: the
    receipts it queued."""
    claim, seen = {'id': 'a'*32, 'model': SOL, 'effort': 'high', 'pairs': [], 'previous': None, 'exchanges': [
        {'conversation_id': 'c', 'saved_at': 1, 'messages': ['1'], 'message': 'i like tea'}]}, []

    async def api(method, path, payload=None):
        if path.endswith('/claim'):
            return claim
        return state if path == '/agent/state' else {'ready': not withdrawn, 'ok': True}

    async def fenced():
        if withdrawn:
            raise AuthorErased()
    changed = AsyncMock(side_effect=[set()] + [{'1'} if withdrawn else set()] * 2)
    monkeypatch.setattr(fri_member_summary, 'changed', changed)
    monkeypatch.setattr(fri_member_summary, 'readable', lambda *_: True)
    state = {**OPENAI, 'config': {'attention_model': SOL, 'attention_effort': 'high'}}
    agent = an_agent(chat, state)
    agent.fri.api, agent.queue_usage = AsyncMock(side_effect=api), lambda *a, **k: seen.append((a, k))
    agent.saved_turns = SimpleNamespace(withholding=lambda: False, withheld=lambda ids: False)
    erased = AsyncMock(return_value=withdrawn)
    actions = SimpleNamespace(agent=agent, fri=agent.fri, model=SOL, effort='high', fenced=fenced)

    async def run():
        await {'run': lambda: agent.run('summary', 'Check.', {}, SCHEMA, model=SOL, effort='high', erased=erased),
               'owner settings': lambda: agent.settings_requested('be nicer', erased),
               'web': lambda: Actions.lookup_public(actions, 'What happened?'),
               'reply checks': lambda: fri_reply_checks.check(agent),
               'member summary': lambda: fri_member_summary.build(agent)}[name]()
    with contextlib.suppress(AuthorErased):
        asyncio.run(run())
    return seen


def told(name):
    return answer('web') if name == 'web' else (200, sse({'type': 'response.completed', 'response': {
        'usage': USAGE, 'output': [{'type': 'message', 'content': [{'type': 'output_text', 'text': INTERNAL[name]}]}]}}))


@pytest.mark.parametrize('name', INTERNAL)
def test_with_openai_chosen_fris_own_calls_keep_their_request_and_report_its_cost(claude, key, monkeypatch, name):  # noqa: F811
    chat, sent = openai(told(name), token=lambda: 'plan-token')
    [(call, extra)] = internal(name, chat, monkeypatch)
    assert (call[1:3], call[4], extra['cost_micros']) == ((SOL, 'high'), 'completed', 12530 if name == 'web' else 2530)
    monkeypatch.delenv('FRI_OPENAI_KEY_FILE')
    [(call, extra)] = internal(name, chat, monkeypatch)
    assert (call[1:3], call[4], extra.get('cost_micros')) == ((SOL, 'high'), 'completed', None)
    assert [request.headers['authorization'] for request in sent] == ['Bearer ' + KEY, 'Bearer plan-token']
    assert sent[0].content == sent[1].content and FakeClaude.requests == []


@pytest.mark.parametrize('name', INTERNAL)
def test_with_openai_chosen_a_withdrawn_message_or_a_missing_key_sends_nothing(claude, key, monkeypatch, name):  # noqa: F811
    chat, sent = openai(told(name))
    assert internal(name, chat, monkeypatch, withdrawn=True) == []
    key.unlink()
    internal(name, chat, monkeypatch)
    assert sent == [] and chat.openai_refused['reason'] == 'auth' and FakeClaude.requests == []


@pytest.mark.parametrize('name', INTERNAL)
def test_with_openai_chosen_a_refused_call_of_fris_own_is_not_handed_to_claude(claude, key, monkeypatch, name):  # noqa: F811
    chat, sent = openai(refusal(429, LIMITS[0]))
    [(call, extra)] = internal(name, chat, monkeypatch)
    assert (call[1:3], call[4], extra['cost_micros']) == ((SOL, 'high'), 'failed', None)
    assert len(sent) == 1 and FakeClaude.requests == []


def test_the_patch_notes_draft_uses_the_key_and_reports_its_cost(claude, key, monkeypatch, tmp_path):  # noqa: F811
    FakeClaude.outcome, posted = limited(), []
    chat, sent = openai((200, sse({'type': 'response.completed', 'response': {'usage': USAGE, 'output': [
        {'type': 'message', 'content': [{'type': 'output_text', 'text': '{"notes": "new things"}'}]}]}})))

    def controller(request):
        if request.url.path == '/chat/usage/report':
            posted.append(body(request))
        return httpx.Response(200, json={'chat_model': SOL, 'chat_effort': 'high', 'config': {}, **CLAUDE})
    monkeypatch.setenv('GENE_FRI_TOKEN', 'fictional-token')
    monkeypatch.setenv('FRI_DATA', str(tmp_path))
    monkeypatch.setattr('fri.fri_chat.Chat', lambda subscription: chat)
    monkeypatch.setattr('fri.state.embed.local_client', lambda headers: httpx.AsyncClient(
        transport=httpx.MockTransport(controller), base_url='http://local'))
    assert asyncio.run(fri_patch_notes.draft_from_controller('1.2.0', 'facts')) == 'new things'
    assert [request.headers['authorization'] for request in sent] == ['Bearer ' + KEY]
    assert [(r['provider'], r['model'], r['cost_micros']) for r in posted] == [
        ('claude', 'claude-opus-5-6', None), ('chatgpt', ASTRA, 10120)]


@pytest.mark.parametrize('client,content', [*((client, None) for client in CLIENTS), *(('reply', content) for content in (
    '', ' \n', 'sk-synthetic two', 'sk-synthetic\nsecond', 'sk-synthétic', 'sk-\x07synthetic'))])
def test_an_unusable_key_file_sends_nothing_and_never_falls_through_to_the_plan(claude, key, caplog, client, content):  # noqa: F811
    caplog.set_level(logging.DEBUG)
    key.unlink() if content is None else key.write_text(content)
    FakeClaude.outcome = limited()
    chat, sent = openai(answer(client))
    result, seen = ask(client, chat)
    assert sent == [] and chat.openai_refused['reason'] == 'auth'
    if client == 'reply':
        assert (result.status, result.error, seen[-1][4]) == ('failed', RATE_LIMITED, 'auth')
    else:
        assert result[2] == 'failed'
    assert 'synth' not in caplog.text + repr(result) + repr(seen) + repr(chat.openai_refused)


def test_graders_use_the_key_with_their_own_model_and_effort_and_never_the_plan(claude, key):  # noqa: F811
    for model, effort in ((SOL, 'high'), ('gpt-6.1-sol', 'medium'), (TERRA, 'low')):
        chat, sent = openai(answer('background'))
        chat.openai_refused, recorded = {'reason': 'limit', 'at': 1.0}, []
        value = asyncio.run(analyze(chat, 'Grade.', {}, model, effort, SCHEMA, provider='chatgpt',
                                    record=lambda *attempt: recorded.append(attempt)))
        assert value[2] == 'completed' and chat.openai_refused is None
        assert [(r.headers['authorization'], body(r)['model'], body(r)['reasoning']) for r in sent] == [
            ('Bearer ' + KEY, model, {'effort': effort})]
        assert [(a[:3], a[4]) for a in recorded] == [(('chatgpt', model, effort), None)]
    assert FakeClaude.requests == []


GRADED = {'sass': ':grade', 'requests': '_judge'}  # A suite per judge, and what its rows' names end with.
VERDICT = 200, sse({'type': 'response.completed', 'response': {'usage': USAGE, 'output': [
    {'type': 'message', 'content': [{'type': 'output_text', 'text': '{"verdict": "pass", "reason": "fine"}'}]}]}})


def graded_run(monkeypatch, tmp_path, suite, *answers, token=no_plan, **options):
    """An eval whose replies are canned and whose graders are real: the graders' requests, outcomes and receipts."""
    chat, sent = openai(*answers, token=token)

    async def reply(text, context):
        return ChatResult(status='completed', reply='sure.', provider='claude', model='claude-opus-5-6')
    chat.respond = reply
    cases, _, posted = run_main(monkeypatch, tmp_path, suite=suite, chat=chat, status=CLAUDE, **options)
    receipts = [report for report in posted if report.get('provider') != 'claude']
    grades = {name: case for name, case in cases.items() if name.endswith(GRADED[suite])}
    assert len(grades) == len(receipts) > 5
    return sent, grades, cases, receipts


@pytest.mark.parametrize('suite', GRADED)
def test_a_grades_request_is_the_same_with_and_without_a_key(claude, key, monkeypatch, tmp_path, suite):  # noqa: F811
    keyed, *_ = graded_run(monkeypatch, tmp_path, suite, VERDICT)
    monkeypatch.delenv('FRI_OPENAI_KEY_FILE')
    plan, *_ = graded_run(monkeypatch, tmp_path, suite, VERDICT, token=lambda: 'plan-token')
    assert {r.headers['authorization'] for r in keyed} == {'Bearer ' + KEY}
    assert {r.headers['authorization'] for r in plan} == {'Bearer plan-token'}
    assert [r.content for r in keyed] == [r.content for r in plan]
    assert {(body(r)['model'], body(r)['reasoning']['effort']) for r in keyed} == {('gpt-6.1-sol', 'high')}


@pytest.mark.parametrize('suite', GRADED)
def test_a_keyed_grades_cost_reaches_its_receipt(claude, key, monkeypatch, tmp_path, suite):  # noqa: F811
    _, grades, _, receipts = graded_run(monkeypatch, tmp_path, suite, VERDICT, grader={'model': TERRA, 'effort': 'low'})
    assert {case['outcome'] for case in grades.values()} == {'pass'}
    assert {(r['provider'], r['model'], r['effort'], r['cost_micros'], r['status'], r['role']) for r in receipts} == {
        ('chatgpt', TERRA, 'low', 1265, 'completed', 'evaluation')}
    assert all(ChatUsage(**r).cost_micros == 1265 for r in receipts)  # The controller takes it.


@pytest.mark.parametrize('suite', GRADED)
def test_without_a_key_the_plan_grades_and_the_receipt_has_no_cost(claude, monkeypatch, tmp_path, suite):  # noqa: F811
    sent, _, _, receipts = graded_run(monkeypatch, tmp_path, suite, VERDICT, token=lambda: 'plan-token')
    assert {r.headers['authorization'] for r in sent} == {'Bearer plan-token'}
    for report in receipts:
        assert report == {'attempt_id': report['attempt_id'], 'model': 'gpt-6.1-sol', 'effort': 'high', 'role': 'evaluation',
                          'status': 'completed', 'counters': {'input_tokens': 1000, 'output_tokens': 100,
                                                              'cached_input_tokens': 300, 'reasoning_output_tokens': None}}


def test_a_claude_graders_receipt_is_unchanged(claude, key, monkeypatch, tmp_path):  # noqa: F811
    FakeClaude.outcome = message('{"verdict": "pass", "reason": "fine"}')
    sent, _, _, receipts = graded_run(monkeypatch, tmp_path, 'sass', VERDICT, grader={'provider': 'claude'})
    assert sent == [] and FakeClaude.requests and not [r for r in receipts if 'provider' in r or 'cost_micros' in r]


@pytest.mark.parametrize('suite', GRADED)
@pytest.mark.parametrize('refused', [None, (401, ''), refusal(429, LIMITS[0]), failed(LIMITS[0])])
def test_a_refused_or_missing_key_leaves_the_grade_unresolved(claude, key, monkeypatch, tmp_path, suite, refused):  # noqa: F811
    if refused is None:
        key.unlink()
    sent, grades, cases, receipts = graded_run(monkeypatch, tmp_path, suite, refused or VERDICT)
    assert {r.headers['authorization'] for r in sent} == ({'Bearer ' + KEY} if refused else set())
    assert {(case['outcome'], case['reason']) for case in grades.values()} == {('unresolved', 'grader_failed')}
    assert suite != 'requests' or {case['outcome'] for case in cases.values()} == {'unresolved'}
    assert {r['status'] for r in receipts} == {'failed'} and not [r for r in receipts if 'cost_micros' in r]
    assert FakeClaude.requests == []


# Without a key.
@pytest.mark.parametrize('client', CLIENTS)
def test_without_a_key_the_plan_answers_with_the_stored_model_and_no_cost(claude, client):  # noqa: F811
    FakeClaude.outcome = limited()
    chat, sent = openai(answer(client), token=lambda: 'plan-token')
    _, seen = ask(client, chat)
    [request] = sent
    assert request.headers['authorization'] == 'Bearer plan-token'
    assert (body(request)['model'], body(request)['reasoning']) == (SOL, {'effort': 'high'})
    assert (seen[1][:3], seen[1][3].cost_micros, chat.openai_refused) == (('chatgpt', SOL, 'high'), None, None)


@pytest.mark.parametrize('status,error,tag', [
    (429, RATE_LIMITED, 'rate_limited'), (503, 'big ai didn’t take', 'overloaded'),
    (401, 'big ai didn’t take', None), (403, 'big ai didn’t take', None)])
def test_without_a_key_refusals_read_as_before(claude, status, error, tag):  # noqa: F811
    FakeClaude.outcome = limited()
    chat, _ = openai(refusal(status, LIMITS[0]), token=lambda: 'plan-token')
    result, seen = ask('reply', chat)
    assert result.error.startswith(error) and seen[-1][4] == tag and chat.openai_refused is None
    for client in ('background', 'web'):
        assert ask(client, chat)[1][-1][4] == tag


@pytest.mark.parametrize('client,event,tag', [
    ('reply', failed(PLAN_LIMIT), 'usage_limit'), ('reply', failed('usage_limit_reached'), 'usage_limit'),
    ('background', failed(PLAN_LIMIT), 'usage_limit'), ('background', failed('usage_limit_reached'), None),
    ('web', failed(PLAN_LIMIT), None),
    *((client, make(code), None) for client in CLIENTS for make, code in (
        (error_event, PLAN_LIMIT), (nested_error, PLAN_LIMIT), (failed, 'rate_limit_exceeded'), (failed, 'insufficient_quota')))])
def test_without_a_key_only_the_plans_own_limit_codes_fail_over(claude, client, event, tag):  # noqa: F811
    chat, _ = openai(event, token=lambda: 'plan-token')
    _, seen = ask(client, chat, OPENAI)
    assert (seen[0][4], len(FakeClaude.requests)) == (tag, 1 if tag else 0)


def test_the_model_list_needs_no_request_with_a_key(key, monkeypatch):
    chat, sent = openai((200, json.dumps({'models': [{'slug': 'gpt-plan', 'visibility': 'list'}]})))
    assert asyncio.run(chat.models()) == sorted({*TIERS, ASTRA, SOL, TERRA}) and not sent
    monkeypatch.delenv('FRI_OPENAI_KEY_FILE')
    chat.subscription.access_token = lambda: 'plan-token'
    assert asyncio.run(chat.models()) == ['gpt-plan'] and len(sent) == 1


# Refusals and limits with a key: every kind for each client; the codes and the order are read by code they share.
FAILURES = [
    ((401, 'private body'), 'auth', RATE_LIMITED, 'auth'), ((403, 'private body'), 'auth', RATE_LIMITED, 'auth'),
    (refusal(429), 'rate_limited', RATE_LIMITED, None), ((429, 'private body, not JSON'), 'rate_limited', RATE_LIMITED, None),
    ((429, '[]'), 'rate_limited', RATE_LIMITED, None), ((503, 'private body'), 'overloaded', CUT_OFF, None),
    (refusal(429, LIMITS[0]), 'usage_limit', RATE_LIMITED, 'limit'),
    *((make(LIMITS[0]), 'usage_limit', RATE_LIMITED, 'limit') for make in (failed, error_event, nested_error)),
    *((make('rate_limit_exceeded'), 'usage_limit', RATE_LIMITED, None) for make in (failed, error_event, nested_error))]


@pytest.mark.parametrize('event,tag,line,state,client,config', [
    *((*failure, client, OPENAI) for failure in FAILURES for client in CLIENTS),
    *((event, *FAILURES[6][1:], 'reply', OPENAI) for code in LIMITS[1:] for event in (refusal(429, code), failed(code))),
    *((*failure, client, CLAUDE) for failure in (FAILURES[0], FAILURES[5], FAILURES[6]) for client in CLIENTS)])
def test_each_refusal_fails_over_once_with_its_line_and_what_the_owner_hears(claude, key, caplog, event, tag, line, state, client, config):  # noqa: F811
    caplog.set_level(logging.DEBUG)
    FakeClaude.outcome = limited()
    chat, sent = openai(event)
    result, seen = ask(client, chat, config)
    assert len(sent) == len(FakeClaude.requests) == 1
    attempt = next(a for a in seen if a[0] == 'chatgpt')
    assert attempt[4] == tag
    if client == 'reply':
        assert attempt[3].error == line
    assert (chat.openai_refused or {}).get('reason') == state
    kept = caplog.text + repr(result) + repr(seen) + repr(chat.openai_refused)
    assert 'private body' not in kept and KEY not in kept


@pytest.mark.parametrize('client', CLIENTS)
def test_a_429_whose_body_breaks_off_is_an_ordinary_rate_limit(claude, key, client):  # noqa: F811
    class Broken(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield b'{"error": {"code": "credit_balance_exh'
            raise httpx.ReadError('gone')
    FakeClaude.outcome = limited()
    chat, _ = openai((429, Broken()))
    _, seen = ask(client, chat, OPENAI)
    assert seen[0][4] == 'rate_limited' and chat.openai_refused is None


@pytest.mark.parametrize('client', CLIENTS)
def test_only_a_completed_call_clears_what_the_owner_hears(claude, key, client):  # noqa: F811
    FakeClaude.outcome, down = limited(), {'reason': 'auth', 'at': 1.0}
    chat, _ = openai((503, ''), refusal(429), failed('server_error'), answer(client))
    chat.openai_refused = down
    for _ in range(3):
        ask(client, chat, OPENAI)
        assert chat.openai_refused is down
    ask(client, chat, OPENAI)
    assert chat.openai_refused is None


@pytest.mark.parametrize('client', CLIENTS)
@pytest.mark.parametrize('make', [failed, error_event, nested_error])
@pytest.mark.parametrize('code,state', [(LIMITS[0], 'limit'), ('rate_limit_exceeded', None)])
def test_a_limit_after_some_output_is_told_but_is_not_a_failover(claude, key, client, make, code, state):  # noqa: F811
    delta = sse({'type': 'response.output_text.delta', 'delta': 'x'})
    chat, _ = openai((200, delta + make(code)[1]))
    _, seen = ask(client, chat, OPENAI)
    assert seen[0][4] is None and seen[0][3].status != 'completed' and FakeClaude.requests == []
    assert (chat.openai_refused or {}).get('reason') == state


# How a limited stream ended.
@pytest.mark.parametrize('with_key', [True, False])
@pytest.mark.parametrize('client', CLIENTS)
@pytest.mark.parametrize('ending', ['failed', 'incomplete'])
def test_a_limited_answer_keeps_the_status_it_ended_with(claude, request, with_key, client, ending):  # noqa: F811
    if with_key:
        request.getfixturevalue('key')
    FakeClaude.outcome = limited()
    chat, _ = openai((200, sse({'type': 'response.' + ending, 'response': {'error': {'code': PLAN_LIMIT}}})),
                     token=lambda: 'plan-token')
    _, seen = ask(client, chat, OPENAI)
    assert (seen[0][3].status, seen[0][4]) == (ending, None if client == 'web' and not with_key else 'usage_limit')


@pytest.mark.parametrize('client', CLIENTS)
def test_a_completed_answer_is_never_a_limit(claude, key, client):  # noqa: F811
    chat, _ = openai((200, sse({'type': 'response.completed', 'response': {'error': {'code': LIMITS[0]}}})))
    _, seen = ask(client, chat, OPENAI)
    assert seen[0][4] is None and chat.openai_refused is None and FakeClaude.requests == []


@pytest.mark.parametrize('client', CLIENTS)
def test_a_message_withdrawn_before_the_backup_sends_nothing_on_the_key(claude, key, client):  # noqa: F811
    FakeClaude.outcome, order = limited(), []
    chat, sent = openai(answer(client))
    signed_in = chat.headers

    async def headers():
        order.append('signed in')
        return await signed_in()

    async def ready():
        order.append('checked')
        if len(order) == 1:
            return True
        raise AuthorErased()
    chat.headers = headers
    with pytest.raises(AuthorErased):
        ask(client, chat, ready=ready)
    assert sent == [] and len(FakeClaude.requests) == 1
    assert order == ['checked', 'signed in', 'checked']  # The last check follows the sign-in.


# Cost.
@pytest.mark.parametrize('client', CLIENTS)
def test_a_keyed_call_costs_its_tokens_at_their_own_prices(claude, key, client):  # noqa: F811
    chat, _ = openai(answer(client, searches=[{'type': 'search'}, None, {'type': 'open_page'}, {}]))
    _, seen = ask(client, chat, OPENAI)
    attempt = seen[0][3]  # 1000 input tokens: 300 cached, 200 written to the cache, 500 neither.
    assert attempt.cost_micros == 500*2 + 100*10 + 30 + 500 + (30_000 if client == 'web' else 0)
    assert attempt.counters == {'input_tokens': 1000, 'output_tokens': 100, 'cached_input_tokens': 300,
                                'reasoning_output_tokens': None}
    chat, _ = openai(answer(client))
    _, seen = ask(client, chat, OPENAI, model='gpt-synthetic')
    assert seen[0][3].cost_micros is None and seen[0][3].counters['input_tokens'] == 1000


@pytest.mark.parametrize('usage,cost', [
    ({}, None), ({'input_tokens': 5}, None), ({'input_tokens': 5, 'output_tokens': 1}, 20),
    ({'input_tokens': 5, 'output_tokens': 0, 'input_tokens_details': {'cached_tokens': 10}}, 1)])
def test_missing_and_overlapping_counts_never_make_up_a_cost(claude, key, usage, cost):  # noqa: F811
    _, seen = ask('reply', openai(answer('reply', usage))[0], OPENAI)
    assert seen[0][3].cost_micros == cost


def test_a_web_lookup_that_fails_after_searching_keeps_its_cost(claude, key):  # noqa: F811
    item = {'type': 'web_search_call', 'id': 's', 'status': 'completed', 'action': {'type': 'search'}}
    unverified = sse({'type': 'response.completed', 'response': {'usage': USAGE, 'output': [item]}})
    partial = sse({'type': 'response.output_item.done', 'item': item}, {'type': 'response.incomplete', 'response': {'usage': USAGE}})
    many = answer('web', searches=[{'type': 'search'}] * 6)[1]
    for text, searches in ((unverified, 1), (partial, 1), (many, 6)):
        result, seen = ask('web', openai((200, text))[0], OPENAI)
        assert result[2] != 'completed' and seen[0][3].cost_micros == 2530 + searches*10_000


def test_a_web_lookup_ended_by_a_limit_keeps_the_cost_of_the_searches_it_lists(claude, key):  # noqa: F811
    output = [{'type': 'web_search_call', 'id': f's{n}', 'status': 'completed', 'action': {'type': 'search'}} for n in range(2)]
    FakeClaude.outcome = limited()
    chat, _ = openai((200, sse({'type': 'response.failed', 'response': {
        'usage': USAGE, 'output': output, 'error': {'code': LIMITS[0]}}})))
    _, seen = ask('web', chat, OPENAI)
    assert (seen[0][3].cost_micros, seen[0][4], len(FakeClaude.requests)) == (2530 + 20_000, 'usage_limit', 1)


def test_a_receipt_carries_a_cost_whenever_there_is_one(tmp_path):
    report = {'attempt_id': 'a', 'model': SOL}
    assert save_receipt(tmp_path, report, 'chatgpt', 7) == {**report, 'provider': 'chatgpt', 'cost_micros': 7}
    assert save_receipt(tmp_path, report, 'chatgpt', 0)['cost_micros'] == 0
    assert save_receipt(tmp_path, report, 'chatgpt', None) == report
    assert json.loads((tmp_path / 'a.json').read_text()) == report


# Which model backs up which.
@pytest.mark.parametrize('stored,effort,chosen,backup', [
    (SOL, 'high', '', (ASTRA, 'low')), ('gpt-6.1-sol', 'medium', '', (ASTRA, 'low')),
    ('gpt-synthetic', 'high', '', (ASTRA, 'low')), (TERRA, 'medium', '', (SOL, 'medium')),
    ('gpt-6-luna', 'low', '', (TERRA, 'medium')), ('gpt-6-luna', 'medium', '', (TERRA, 'medium')),
    (SOL, 'high', 'claude-opus-5-5', (ASTRA, 'low')), (SOL, 'high', 'claude-sonnet-5-5', (SOL, 'medium')),
    (SOL, 'high', 'claude-sonnet-5-6', (SOL, 'medium')), (SOL, 'high', 'claude-future-9', (ASTRA, 'low'))])
def test_the_backup_follows_the_claude_model(key, monkeypatch, stored, effort, chosen, backup):
    config = {'claude_chat_model': chosen}
    claude_model = chosen or TIERS.get(stored, 'claude-opus-5-6')
    assert route({**config, **CLAUDE}, stored, effort) == [('claude', claude_model, effort), ('chatgpt', *backup)]
    guard = {**config, 'provider': 'chatgpt', 'claude_spend_guard': True}
    assert route(guard, stored, effort) == route({**guard, 'model_provider': 'claude'}, stored, effort) == [('chatgpt', *backup)]
    kept = route({**config, **CLAUDE, 'keep_effort': True}, stored, effort)
    assert kept == [('claude', claude_model, effort), ('chatgpt', backup[0], effort)]
    plan = ('chatgpt', stored, effort)
    assert route({**guard, 'model_provider': 'chatgpt'}, stored, effort) == [plan]  # The owner chose OpenAI.
    assert route({**config, **OPENAI}, stored, effort) == route(config, stored, effort) == [plan, ('claude', claude_model, effort)]
    monkeypatch.setenv('FRI_OPENAI_KEY_FILE', '')
    assert route({**config, **CLAUDE}, stored, effort) == [('claude', claude_model, effort), plan]
    assert route(guard, stored, effort) == [plan]


def test_every_backup_model_has_a_price():
    assert all(cost_micros(model, 1, 1) for model in [*TIERS, *(model for model, _ in BACKUPS.values())])


def test_claudes_request_is_the_same_with_and_without_a_key(claude, key, monkeypatch):  # noqa: F811
    ask('reply', openai(answer('reply'))[0])
    monkeypatch.delenv('FRI_OPENAI_KEY_FILE')
    ask('reply', openai(answer('reply'), token=lambda: 'plan-token')[0])
    first, second = (json.dumps(request) for request in FakeClaude.requests)
    assert first == second


# The agent's side.
def an_agent(chat, state, fresh=ControllerUnavailable('down')):
    async def api(method, path, payload=None):
        if path == '/agent/state':
            if isinstance(fresh, Exception):
                raise fresh
            return fresh
        return {'active_sha': 'a'*40, 'paused': False}
    agent = Agent(SimpleNamespace(chat=chat, api=AsyncMock(side_effect=api), deliver_usage=Mock(), flush_usage=AsyncMock()))
    agent.state = state
    agent.queue_usage = Mock()
    return agent


@pytest.mark.parametrize('role', ['summary', 'investigation'])
@pytest.mark.parametrize('state,model', [
    ({'provider': 'claude', 'model_provider': 'claude'}, ASTRA),
    ({'provider': 'chatgpt', 'model_provider': 'claude', 'claude_spend_guard': True}, ASTRA),
    ({'provider': 'chatgpt', 'model_provider': 'chatgpt'}, SOL), ({}, SOL)])
def test_when_the_state_cannot_be_read_the_backup_alone_answers(claude, key, state, model, role):  # noqa: F811
    chat, sent = openai(answer('background'))

    async def run():
        options = await an_agent(chat, state).analysis_options(role)
        return await analyze(chat, 'Check.', {}, SOL, 'high', SCHEMA, **options)
    assert asyncio.run(run())[2] == 'completed'
    assert [(body(request)['model'], body(request)['reasoning']['effort']) for request in sent] == [
        (model, 'low' if model == ASTRA and role == 'summary' else 'high')] and FakeClaude.requests == []


@pytest.mark.parametrize('down,label', [(False, ['claude-opus-5-6', 'high']), (True, [ASTRA, 'low'])])
def test_run_tells_which_model_answered(claude, key, down, label):  # noqa: F811
    FakeClaude.outcome = limited() if down else message('{"answer": "ok"}')
    state = {'provider': 'claude', 'model_provider': 'claude'}
    agent, answered = an_agent(openai(answer('background'))[0], state, state), []
    assert asyncio.run(agent.run('summary', 'Check.', {}, SCHEMA, model=SOL, effort='high', answered=answered))[2] == 'completed'
    assert answered == label


async def error_diagnosis(agent):
    channel = SimpleNamespace(id=1, guild=SimpleNamespace(id=123))
    agent.fri.get_channel, agent.fri.guild_id, agent.allowed = lambda _: channel, 123, lambda _: True
    await agent.investigate(1, {'id': '5', 'text': 'Track stuck'})


async def report_diagnosis(agent):
    report = SimpleNamespace(id=5, author=SimpleNamespace(id=20), webhook_id=None, content='gene is down')
    report.channel = SimpleNamespace(fetch_message=AsyncMock(return_value=report))
    agent.fri.guild_id, agent.fri.owner_id, agent.fri.api.side_effect = 123, 10, None
    agent.fri.api.return_value = {'revision': 0, 'receipts': [], **CLAUDE, **agent.state}
    actions, run = Actions(agent, 20, 0, True), agent.run
    actions.event, actions.message, actions.scope = report, report.content, {}
    actions.channels, actions.fenced = AsyncMock(return_value=['1']), AsyncMock()

    async def triaged(role, *args, **options):
        return ({'action': 'investigate', 'source_id': '5'}, {}, 'completed') if role == 'attention' else await run(role, *args, **options)
    agent.run = triaged
    result = await actions.diagnose()
    assert (result['diagnosis_model'], result['diagnosis_effort']) == (ASTRA, 'high')


@pytest.mark.parametrize('guarded', [False, True])
@pytest.mark.parametrize('diagnosis', [error_diagnosis, report_diagnosis])
def test_both_diagnoses_of_gene_ask_the_backup_at_high(claude, key, diagnosis, guarded):  # noqa: F811
    FakeClaude.outcome = limited()
    chat, sent = openai(answer('background'))
    state = {'provider': 'chatgpt' if guarded else 'claude', 'model_provider': 'claude', 'claude_spend_guard': guarded}
    asyncio.run(diagnosis(an_agent(chat, state, state)))
    assert [(body(request)['model'], body(request)['reasoning']['effort']) for request in sent] == [(ASTRA, 'high')]
    assert len(FakeClaude.requests) == (0 if guarded else 1)


@pytest.mark.parametrize('with_key', [True, False])
def test_an_eval_under_the_spend_guard_expects_the_backup_that_answers(monkeypatch, tmp_path, request, with_key):
    if with_key:
        request.getfixturevalue('key')
    model = ASTRA if with_key else 'gpt-6.1-sol'

    async def respond(text, context):
        return ChatResult(status='completed', reply='sure.', provider='chatgpt', model=model)
    cases, _, _ = run_main(monkeypatch, tmp_path, respond, suite='pronouns', status={
        'model_provider': 'claude', 'claude_spend_guard': True})
    assert cases and not [case for case in cases.values() if case.get('reason') == 'responder_mismatch']


@pytest.mark.parametrize('chosen,model', [('chatgpt', 'gpt-6.1-sol'), ('claude', ASTRA)])
def test_an_eval_under_the_spend_guard_answers_on_the_owners_choice(claude, key, monkeypatch, tmp_path, chosen, model):  # noqa: F811
    chat, sent = openai(answer('reply'))
    cases, _, _ = run_main(monkeypatch, tmp_path, suite='pronouns', chat=chat, status={
        'provider': 'chatgpt', 'model_provider': chosen, 'claude_spend_guard': True})
    assert {body(request)['model'] for request in sent} == {model}
    assert cases and not [case for case in cases.values() if case.get('reason') == 'responder_mismatch']


@pytest.mark.parametrize('chosen', ['chatgpt', 'claude'])
def test_the_spend_guard_keeps_a_forced_claude_eval_and_a_claude_grader_from_claude(claude, key, monkeypatch, tmp_path, chosen):  # noqa: F811
    chat, sent = openai(answer('reply'))
    guard = {'provider': 'chatgpt', 'model_provider': chosen, 'claude_spend_guard': True}
    _, stopped, _ = run_main(monkeypatch, tmp_path, suite='pronouns', chat=chat, status=guard, provider='claude')
    assert stopped == 'Gene’s Claude spend guard is active' and sent == []
    run_main(monkeypatch, tmp_path, suite='sass', chat=chat, status=guard, grader={'provider': 'claude'})
    assert sent and FakeClaude.requests == []


# Names on screen.
STATE = {'coding': 'on', 'chat_model': SOL, 'chat_effort': 'high',
         'active_sha': 'abc', 'jobs': {}, 'provider': 'claude', 'model_provider': 'claude', 'claude_chat_model': '',
         'claude_spend_guard': False, 'version': 1, 'selected': SOL, 'models': [SOL]}


def screen(monkeypatch, show, state=None, rows=(), skipped=None):
    """The card `show(cog, interaction)` puts up."""
    cards, cog = [], SimpleNamespace(chat=SimpleNamespace(latched=lambda: skipped))

    async def api(method, path, payload=None):
        return list(rows) if path.endswith('usage') else {**STATE, **(state or {})}

    async def reply(cog, interaction, text=None, *, embed=None, **options):
        cards.append(embed)
    cog.api = api
    monkeypatch.setattr(fri_panel, 'reply', reply)
    monkeypatch.setattr(fri_panel, 'defer_panel', AsyncMock())

    async def run():
        await show(cog, SimpleNamespace(guild_id=1, user=SimpleNamespace(id=10)))
    asyncio.run(run())
    return cards[0]


async def status(cog, interaction):
    view = fri_panel.HomeView(cog, 10)
    await next(item for item in view.children if getattr(item, 'label', None) == 'Status').callback(interaction)


async def usage_card(cog, interaction):
    view = fri_panel.SettingsView(cog, 10)
    await next(item for item in view.children if getattr(item, 'label', None) == 'Usage').callback(interaction)


GUARDED = {'provider': 'chatgpt', 'claude_spend_guard': True}
CHOSE_OPENAI = {'provider': 'chatgpt', 'model_provider': 'chatgpt'}


@pytest.mark.parametrize('with_key,state,lines', [
    (True, {}, ['Chat: **claude-opus-5-6** · high · Claude API', 'Backup: **gpt-6.3-astra** · low · OpenAI API']),
    (False, {}, ['Chat: **claude-opus-5-6** · high · Claude API', 'Backup: **gpt-6.2-sol** · high · ChatGPT plan']),
    (True, GUARDED, ['Chat: **gpt-6.3-astra** · low · OpenAI API']),
    (False, GUARDED, ['Chat: **gpt-6.2-sol** · high · ChatGPT plan']),
    (True, CHOSE_OPENAI, ['Chat: **gpt-6.2-sol** · high · OpenAI API', 'Backup: **claude-opus-5-6** · high · Claude API'])])
def test_status_and_the_chat_model_card_name_what_answers(monkeypatch, request, with_key, state, lines):
    if with_key:
        request.getfixturevalue('key')
    assert screen(monkeypatch, status, state).description.split('\n') == [
        'Coding: on', *lines, 'Release: `abc`', '', 'No requests yet.']
    shown = screen(monkeypatch, fri_panel.show_chat_models, {**state, 'effort': 'high'}).description.split('\n')
    assert shown == [*lines, 'OpenAI model setting: **gpt-6.2-sol** · **high**', 'Claude reply model: **Automatic**.',
                     *(['Claude is paused by the monthly spend guard.'] if state is GUARDED else [])]


@pytest.mark.parametrize('with_key,state,line', [
    (True, {}, 'Chat: **gpt-6.3-astra** · low · OpenAI API'), (False, {}, 'Chat: **gpt-6.2-sol** · high · ChatGPT plan'),
    (True, CHOSE_OPENAI, 'Chat: **gpt-6.2-sol** · high · OpenAI API'),
    (False, CHOSE_OPENAI, 'Chat: **gpt-6.2-sol** · high · ChatGPT plan')])
def test_neither_card_names_claude_as_answering_while_it_is_skipped(monkeypatch, request, with_key, state, line):
    if with_key:
        request.getfixturevalue('key')
    skipped = {'reason': 'billing', 'since': 1.0, 'until': 2.0}
    assert screen(monkeypatch, status, state, skipped=skipped).description.split('\n')[1:3] == [line, 'Release: `abc`']
    shown = screen(monkeypatch, fri_panel.show_chat_models, {**state, 'effort': 'high'}, skipped=skipped).description
    assert shown.split('\n')[:2] == [line, 'OpenAI model setting: **gpt-6.2-sol** · **high**']


def test_the_provider_menu_names_the_key(key):
    [menu] = [item for item in panel().children if getattr(item, 'placeholder', None) == 'Reply provider and Claude model']
    assert (menu.options[0].label, menu.options[0].value) == ('OpenAI API', 'chatgpt')


def test_the_usage_card_names_the_plan_only_without_a_key(claude, key, monkeypatch):  # noqa: F811
    card = screen(monkeypatch, usage_card)
    assert card.title == 'Usage' and card.description.startswith('OpenAI calls are billed to your API key.')
    assert card.description.endswith('[OpenAI usage](https://platform.openai.com/usage)')
    chat = card.description.replace('**Development (Claude plan)**', '').lower()  # Gene's worker has its own plan.
    assert not [word for word in ('plan', 'subscription', 'chatgpt', 'quota') if word in chat]
    monkeypatch.delenv('FRI_OPENAI_KEY_FILE')
    card = screen(monkeypatch, usage_card)
    assert card.title == 'Subscription usage'
    assert card.description.startswith('Uses your ChatGPT plan. No app token budget. Counts are recorded usage, not '
                                       'remaining quota.\nWhen the plan is rate limited, replies fall back to Claude')
    assert card.description.endswith('[Account limits and resets](https://chatgpt.com/settings/usage)')


def test_the_month_adds_openais_spend_only_when_some_was_recorded():
    rows = [{'provider': 'claude', 'cost_micros': 1_500_000}, {'provider': 'chatgpt', 'cost_micros': None, 'unknown_cost_attempts': 4}]
    line = 'claude spend this UTC month: **$1.50**'
    assert claude_month_to_date(rows) == line
    rows += [{'provider': 'chatgpt', 'cost_micros': 2_000_000}, {'provider': 'chatgpt', 'cost_micros': 340_000}]
    assert claude_month_to_date(rows) == line + '\nopenai api spend this UTC month: **$2.34**'


@pytest.mark.parametrize('with_key,word', [(True, 'openai'), (False, 'subscription')])
def test_a_refreshed_model_list_is_named_for_its_provider(request, with_key, word):
    if with_key:
        request.getfixturevalue('key')
    agent = an_agent(SimpleNamespace(models=AsyncMock(return_value=[SOL])), {})
    agent.fri.owner_id = 10
    agent.fri.guild_id = 123
    asked = SimpleNamespace(author=SimpleNamespace(id=10), guild=None, reply=AsyncMock(), id=5,
                            channel=SimpleNamespace(id=1, parent_id=None))
    asyncio.run(agent.owner_control(asked, 'refresh your models'))
    assert asked.reply.await_args.args[0] == f'available {word} models: gpt-6.2-sol. selected models were kept.'


# What the owner hears.
def listen(subject):
    sent = []
    channel = Mock(spec=discord.DMChannel, id=5, guild=None, recipient=SimpleNamespace(id=7))
    channel.send = AsyncMock(side_effect=lambda text, **_: sent.append(text))
    subject.get_user = lambda _: SimpleNamespace(create_dm=AsyncMock(return_value=channel))
    return sent


def tick(subject):
    asyncio.run(subject.subscription_notice())


DAY = 86400
NOON = time.time() // DAY * DAY + DAY / 2  # Today at 12:00 UTC.


@pytest.mark.parametrize('reason', ['auth', 'limit'])
def test_the_owner_hears_once_a_day_that_the_key_was_refused(bot, monkeypatch, reason):  # noqa: F811
    clock, gmtime = [NOON], time.gmtime
    monkeypatch.setattr(runtime.time, 'gmtime', lambda at=None: gmtime(clock[0] if at is None else at))
    sent = listen(bot)
    bot.chat.openai_refused = {'reason': reason, 'at': NOON - 60}
    tick(bot)
    bot.chat.openai_refused = {'reason': reason, 'at': NOON}  # Again the same day.
    tick(bot)
    restarted = runtime.Fri()  # Same data directory, nothing in memory.
    restarted.chat.openai_refused, restarted.get_user = bot.chat.openai_refused, bot.get_user
    tick(restarted)
    assert sent == [runtime.OPENAI_NOTICES[reason]]
    clock[0] += DAY
    tick(bot)
    assert len(sent) == 1  # Yesterday's failure isn't news.
    bot.chat.openai_refused = {'reason': reason, 'at': NOON + DAY}
    tick(bot)
    assert sent == [runtime.OPENAI_NOTICES[reason]] * 2


@pytest.fixture
def clock(monkeypatch):
    """The wall clock the owner notices read, ten seconds before midnight UTC."""
    now, gmtime = [NOON + DAY/2 - 10], time.gmtime
    monkeypatch.setattr(runtime.time, 'gmtime', lambda at=None: gmtime(now[0] if at is None else at))
    return now


@pytest.mark.parametrize('earlier', [None, DAY])
def test_a_refusal_just_before_midnight_is_told_just_after_it_and_once_that_day(bot, clock, earlier):  # noqa: F811
    sent, day = listen(bot), runtime.OPENAI_NOTICES['auth']
    if earlier:  # Told the day before, too.
        bot.data.mkdir(parents=True, exist_ok=True)
        (bot.data / 'openai-notice.json').write_text(json.dumps({'day': time.strftime('%Y-%m-%d', time.gmtime(clock[0] - earlier))}))
    bot.chat.openai_refused = {'reason': 'auth', 'at': clock[0]}
    clock[0] += 15
    tick(bot)
    assert sent == [day]
    bot.chat.openai_refused = {'reason': 'auth', 'at': clock[0] + 60}  # Again, on the day it was told.
    tick(bot)
    assert sent == [day]
    bot.chat.openai_refused = {'reason': 'auth', 'at': clock[0] + DAY}
    clock[0] += DAY
    tick(bot)
    assert sent == [day] * 2


@pytest.mark.parametrize('name', ['claude', 'openai'])
def test_a_notice_whose_channel_opens_across_midnight_counts_for_the_day_it_was_sent(bot, clock, name):  # noqa: F811
    sent = listen(bot)
    owner = bot.get_user(None)
    channel = owner.create_dm.return_value

    async def slow():
        clock[0] += 15
        return channel
    owner.create_dm = slow
    bot.get_user = lambda _: owner
    if name == 'claude':
        bot.chat.claude_off = (time.monotonic() + 600, 'auth', clock[0])
    else:
        bot.chat.openai_refused = {'reason': 'auth', 'at': clock[0]}
    tick(bot)
    if name == 'openai':
        bot.chat.openai_refused = {'reason': 'auth', 'at': clock[0]}
    tick(bot)
    assert len(sent) == 1
    clock[0] += DAY
    tick(bot)
    assert len(sent) == (2 if name == 'claude' else 1)  # Claude still skipped is news each day, as before.


def test_both_providers_notices_go_out_and_a_cleared_one_stays_quiet(bot, key):  # noqa: F811
    sent = listen(bot)
    tick(bot)
    assert sent == []
    bot.chat.claude_off = (time.monotonic() + 600, 'billing', time.time())
    bot.chat.openai_refused = {'reason': 'auth', 'at': time.time()}
    tick(bot)
    assert sent == [runtime.CLAUDE_NOTICES['billing'].replace('the chatgpt plan', 'the openai api'), runtime.OPENAI_NOTICES['auth']]
    assert 'stay on the openai api.' in sent[0] and 'chatgpt' not in ''.join(sent)


def test_the_plans_sign_in_notice_is_only_for_the_plan(bot, key, monkeypatch):  # noqa: F811
    sent = listen(bot)
    bot.chat.subscription.refused = 1
    tick(bot)
    assert sent == []
    monkeypatch.delitem(runtime.os.environ, 'FRI_OPENAI_KEY_FILE')
    tick(bot)
    assert sent == [runtime.SIGN_IN_NOTICE]


@pytest.mark.parametrize('event,reason', [((401, 'private body'), 'auth'), (refusal(429, LIMITS[0]), 'limit')])
def test_neither_the_key_nor_the_body_reaches_the_health_file_the_receipts_the_logs_or_the_owner(
        bot, claude, key, caplog, event, reason):  # noqa: F811
    caplog.set_level(logging.DEBUG)
    FakeClaude.outcome = limited()
    bot.chat, _ = openai(event)
    bot.deliver_usage, bot.agent, sent = Mock(), None, listen(bot)
    bot.is_ready = lambda: False
    with pytest.raises(runtime.commands.UserFeedbackCheckFailure, match='wallet'):
        asyncio.run(bot.chat_once('hi', context(**CLAUDE)))
    asyncio.run(runtime.Fri.health.coro(bot))
    tick(bot)
    health = json.loads((bot.data / 'fri-health.json').read_text())
    assert set(health['openai_refused']) == {'reason', 'at'} and health['openai_refused']['reason'] == reason
    kept = caplog.text + ''.join(path.read_text() for path in bot.data.rglob('*.json')) + ''.join(sent)
    assert len(sent) == 1 and KEY not in kept and 'private body' not in kept
