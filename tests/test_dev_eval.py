"""Dev eval mode (F-8) and the release path it must leave alone. Fake transports and fake key files only: no paid
call, no host, no real key."""

import asyncio
import fcntl
import hashlib
import json
import os
import re
import uuid
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import patch

import httpx
import httpx2
import pytest

from fri import fri_eval
from fri.evals import baselines
from fri.evals import dev as dev_eval
from fri.fri_agent_model import analyze
from fri.fri_chat import Chat, ChatResult
from fri.fri_provider import cost_micros
from fri.subscription import SubscriptionError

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
    snapshot = release_snapshot(tmp_path, monkeypatch, capsys)
    digests = {suite: {name: hashlib.sha256(json.dumps(value, sort_keys=True, separators=(',', ':')).encode()).hexdigest()
                       for name, value in sections.items()} for suite, sections in snapshot.items()}
    with open(GOLDEN) as golden:
        assert digests == json.load(golden)


@pytest.fixture(autouse=True)
def no_ambient_controller(monkeypatch):
    for name in ('GENE_CONTROLLER_URL', 'GENE_FRI_TOKEN', 'FRI_DEV_LEDGER', 'FRI_ANTHROPIC_KEY_FILE'):
        monkeypatch.delenv(name, raising=False)
    for name in dev_eval.openai_credentials(os.environ):  # Whatever the machine running the tests has configured.
        monkeypatch.delenv(name)


# --- dev mode -------------------------------------------------------------------------------------------

KEY = 'sk-fictional-key-text-7731'
MODEL = 'claude-opus-5-5'
REPLY_TOKENS, GRADE_TOKENS = (100, 20), (60, 9)
REPLY_COST, GRADE_COST = cost_micros(MODEL, *REPLY_TOKENS), cost_micros(MODEL, *GRADE_TOKENS)
REPLY = {'response_kind': 'reply', 'allow_closing': False, 'reaction': None, 'reply': 'ok then',
         'request_draft': None, 'notes': [], 'action': None}


def sse(body, tokens):
    def event(kind, **data):
        return f'event: {kind}\ndata: ' + json.dumps({'type': kind, **data}) + '\n\n'
    return ''.join([
        event('message_start', message={'id': 'msg_1', 'type': 'message', 'role': 'assistant', 'model': MODEL,
              'content': [], 'stop_reason': None, 'stop_sequence': None,
              'usage': {'input_tokens': tokens[0], 'output_tokens': 1}}),
        event('content_block_start', index=0, content_block={'type': 'text', 'text': ''}),
        event('content_block_delta', index=0, delta={'type': 'text_delta', 'text': json.dumps(body)}),
        event('content_block_stop', index=0),
        event('message_delta', delta={'stop_reason': 'end_turn', 'stop_sequence': None}, usage={'output_tokens': tokens[1]}),
        event('message_stop')])


class Wire(httpx2.AsyncByteStream):
    """A response body that arrives as a stream, as it does from the network (a pre-read body would bypass metering)."""

    def __init__(self, text):
        self.text = text

    async def __aiter__(self):
        for start in range(0, len(self.text), 200):
            yield self.text[start:start + 200].encode()


class Anthropic(httpx2.AsyncBaseTransport):
    """The fake API behind the guard: scripted Claude answers, every request kept."""

    def __init__(self, status=200):
        self.status, self.requests = status, []

    async def handle_async_request(self, request):
        self.requests.append(request)
        assert request.url.host == 'api.anthropic.com' and any(KEY in value for value in request.headers.values())  # The SDK sent it.
        if self.status != 200:
            return httpx2.Response(self.status, json={'type': 'error', 'error': {'type': 'authentication_error',
                                                                                   'message': 'invalid x-api-key'}})
        schema = json.loads(request.content)['output_config']['format']['schema']
        graded = 'verdict' in schema['properties']
        body, tokens = ({'verdict': 'pass', 'reason': 'fine'}, GRADE_TOKENS) if graded else (REPLY, REPLY_TOKENS)
        return httpx2.Response(200, stream=Wire(sse(body, tokens)), headers={'content-type': 'text/event-stream'})


@pytest.fixture
def dev_env(tmp_path, monkeypatch):
    key = tmp_path / 'fake-key'
    key.write_text(KEY + '\n')
    monkeypatch.setenv('FRI_ANTHROPIC_KEY_FILE', str(key))
    fake = Anthropic()
    reports = []

    def controller(request):
        if request.url.path == '/status':
            return httpx.Response(200, json=STATUS)
        if request.url.path == '/agent/state':
            return httpx.Response(200, json={'config': {'voice_notes': ''}})
        reports.append(json.loads(request.content))
        return httpx.Response(200, json={'ok': True, 'metadata_stored': True})
    monkeypatch.setattr(dev_eval, 'start_controller', lambda root: (httpx.MockTransport(controller), 'fictional-token'))
    monkeypatch.setattr(dev_eval, 'TRANSPORT', fake)

    async def no_network(self, request):
        raise AssertionError('a dev test reached the real network: ' + str(request.url.host))
    for library in (httpx, httpx2):  # Whatever the guard lets through still never leaves the machine.
        monkeypatch.setattr(library.AsyncHTTPTransport, 'handle_async_request', no_network)
    return SimpleNamespace(tmp=tmp_path, fake=fake, ledger=tmp_path / 'ledger.jsonl', reports=reports)


@pytest.fixture
def unit_ceiling(monkeypatch):
    """Each request's ceiling at one micro-dollar, so a test about the running total isn't also about the ceiling
    (test_dev_eval_r3 covers the ceiling with the real one)."""
    monkeypatch.setattr(dev_eval, 'ceiling', lambda request: 1)


def dev_run(env, suite='pronouns', *, max_usd=5, month_cap=50, record=None, **kwargs):
    options = dev_eval.Options(str(env.ledger), max_usd, month_cap, 'bundle-a')
    try:
        return asyncio.run(fri_eval.main(suite, record=record, dev=options, **kwargs))
    except SystemExit as stopped:
        if not str(stopped.code).startswith('Evaluation '):  # A scripted reply may miss a case: that's the score, not a stop.
            raise


def ledger_lines(env):
    return [json.loads(line) for line in env.ledger.read_text().splitlines()] if env.ledger.exists() else []


def seed(env, settled=True, reserved_micros=None, **line):
    """One earlier run: its reservation row, and its settling row unless `settled` is False."""
    at = line.get('at') or datetime.now(UTC).isoformat(timespec='seconds')
    run_id = uuid.uuid4().hex
    settle = {'at': at, 'kind': 'settle', 'run_id': run_id, 'suite': 'pronouns', 'total_micros': 0, 'cases': 3,
              'calls': 1, 'complete': True, **line}
    reserve = {'at': at, 'kind': 'reserve', 'run_id': run_id, 'suite': settle['suite'],
               'reserved_micros': settle['total_micros'] if reserved_micros is None else reserved_micros}
    with open(env.ledger, 'a') as out:
        for row in (reserve, settle) if settled else (reserve,):
            out.write(json.dumps(row) + '\n')


@pytest.mark.parametrize('name', ['GENE_CONTROLLER_URL', 'GENE_FRI_TOKEN'])
def test_dev_refuses_a_production_controller(dev_env, monkeypatch, name):
    monkeypatch.setenv(name, 'anything')
    with pytest.raises(SystemExit, match=name):
        dev_run(dev_env)
    assert not dev_env.fake.requests and not ledger_lines(dev_env)


def test_dev_refuses_without_a_ledger(dev_env):
    with pytest.raises(SystemExit, match='spend ledger'):
        asyncio.run(fri_eval.main('pronouns', dev=dev_eval.Options()))


def test_the_environment_can_name_the_ledger(dev_env, monkeypatch):
    monkeypatch.setenv('FRI_DEV_LEDGER', str(dev_env.ledger))
    asyncio.run(fri_eval.main('pronouns', dev=dev_eval.Options()))
    assert len(ledger_lines(dev_env)) == 2  # Its reservation and its settling row.


def test_dev_refuses_without_a_key_file(dev_env, monkeypatch):
    monkeypatch.delenv('FRI_ANTHROPIC_KEY_FILE')
    with pytest.raises(SystemExit, match='key file'):
        dev_run(dev_env)


@pytest.mark.parametrize('flags', [{'provider': 'chatgpt'}, {'grader': {'provider': 'chatgpt'}}])
def test_dev_never_asks_for_the_plan(dev_env, flags):
    with pytest.raises(SystemExit, match='Claude only'):
        dev_run(dev_env, **flags)
    assert not dev_env.fake.requests


def test_a_dev_run_without_dev_flag_options_is_refused_at_the_command_line():
    with pytest.raises(SystemExit):
        fri_eval.arguments(['--ledger', 'somewhere'])
    assert fri_eval.arguments(['--dev', '--ledger', 'x', '--max-usd', '0.5']).dev.max_usd == 0.5
    assert fri_eval.arguments([]).dev is None


def test_selected_cases_are_counted_graded_and_keyed(dev_env, unit_ceiling):
    record = dev_env.tmp / 'selected.json'
    options = dev_eval.Options(str(dev_env.ledger), 0.2, 50, selected=('gene_queued_receipt',))
    asyncio.run(fri_eval.main('controls', record=str(record), dev=options))
    saved = json.loads(record.read_text())
    fixture = [case for case in baselines.fixtures('controls') if case['name'] == 'gene_queued_receipt']
    assert saved['key']['fixtures'] == baselines.canonical_digest(fixture)
    assert set(saved['cases']) == {'gene_queued_receipt', 'gene_queued_receipt:grade'}
    assert len(dev_env.fake.requests) == 2
    assert ledger_lines(dev_env)[-1]['cases'] == 1


@pytest.mark.parametrize('selected', [('missing',), ('serious_moment', 'serious_moment')])
def test_selected_cases_refuse_before_reservation(dev_env, selected):
    options = dev_eval.Options(str(dev_env.ledger), selected=selected)
    with pytest.raises(SystemExit, match='known unique'):
        asyncio.run(fri_eval.main('friend', record=str(dev_env.tmp / 'result.json'), dev=options))
    assert not dev_env.fake.requests and not ledger_lines(dev_env)


def test_selected_estimate_and_model_refusal(dev_env):
    options = dev_eval.Options(str(dev_env.ledger), 0.19, 50, selected=('serious_moment',))
    with pytest.raises(SystemExit, match='over --max-usd'):
        asyncio.run(fri_eval.main('friend', record=str(dev_env.tmp / 'result.json'), dev=options))
    assert not dev_env.fake.requests and not ledger_lines(dev_env)
    run = dev_eval.Dev(options, 'friend')
    run.settle('claude-sonnet-5-5', {'fresh': 1, 'output': 1}, True, 0)
    with pytest.raises(SystemExit, match='wrong model'):
        run.check()


@pytest.mark.parametrize('result', [ChatResult(status='failed'),
    ChatResult(status='completed', provider='chatgpt', model='claude-opus-5-5')])
def test_selected_incomplete_or_wrong_responder_stops(dev_env, monkeypatch, result):
    async def fake_evaluate(*args, **kwargs):
        yield {'name': 'serious_moment', 'expect': 'care'}, result
    monkeypatch.setattr(fri_eval, 'evaluate', fake_evaluate)
    options = dev_eval.Options(str(dev_env.ledger), selected=('serious_moment',))
    record = dev_env.tmp / 'result.json'
    with pytest.raises(SystemExit, match='incomplete or used the wrong responder'):
        asyncio.run(fri_eval.main('friend', record=str(record), dev=options))
    assert not record.exists() and not dev_env.fake.requests


def test_w2_cold_preflight_uses_sixteen_units():
    options = dev_eval.Options(max_usd=3.2)
    assert dev_eval.preflight('sass', options, [], datetime.now(UTC), w2=True)[:2] == (16, 3_200_000)
    options.max_usd = 3.19
    with pytest.raises(SystemExit, match='over --max-usd'):
        dev_eval.preflight('sass', options, [], datetime.now(UTC), w2=True)


def test_selected_request_uses_its_existing_judge(dev_env, unit_ceiling):
    options = dev_eval.Options(str(dev_env.ledger), selected=('queued_has_not_started',))
    record = dev_env.tmp / 'request.json'
    asyncio.run(fri_eval.main('requests', record=str(record), dev=options))
    assert set(json.loads(record.read_text())['cases']) == {'queued_has_not_started', 'queued_has_not_started_judge'}
    assert len(dev_env.fake.requests) == 2


def test_selected_image_thread_and_memory_snapshots(monkeypatch):
    calls, grades = [], []
    class FakeChat:
        async def respond(self, text, context):
            calls.append((text, json.loads(json.dumps(context))))
            return ChatResult(status='completed', provider='claude', model=MODEL, response_kind='reply', reply='blue square')
    async def grade(chat, model, effort, case, result):
        grades.append(case['name'])
        return {'name': case['name'] + ':grade', 'expect': 'grade', 'passed': True}, ChatResult(status='completed')
    monkeypatch.setattr(fri_eval, 'grade', grade)
    async def collect(suite, selected):
        return [entry async for entry in fri_eval.evaluate(FakeChat(), MODEL, 'high', suite=suite, selected=selected)]
    images = fri_eval.selected_fixtures('images')
    digest = baselines.canonical_digest(images)
    asyncio.run(collect('images', {c['name'] for c in images}))
    assert calls[1][1]['reply_target'][0]['text'] == calls[1][1]['turns'][-1]['reply'] == 'blue square'
    assert baselines.canonical_digest(fri_eval.selected_fixtures('images')) == digest and len(grades) == 2
    calls[:], grades[:] = [], []
    memory = fri_eval.selected_fixtures('memory')
    asyncio.run(collect('memory', {c['name'] for c in memory}))
    assert [c[1]['personal_memory']['notes'] for c in calls] == [c['personal_memory']['notes'] for c in memory]
    assert 'alvvays' in str(calls[1]) and calls[2][1]['personal_memory']['notes'] == [] and len(grades) == 3


def test_selected_image_pair_is_required_before_reservation(dev_env):
    options = dev_eval.Options(str(dev_env.ledger), selected=('informal_photo_right_followup',))
    with pytest.raises(SystemExit, match='known unique'):
        asyncio.run(fri_eval.main('images', record=str(dev_env.tmp / 'result.json'), dev=options))
    assert not dev_env.fake.requests and not ledger_lines(dev_env)


def test_an_estimate_over_max_usd_refuses_before_any_call(dev_env):
    with pytest.raises(SystemExit, match='over --max-usd'):
        dev_run(dev_env, max_usd=0.5)  # 3 cases at the 0.20 default is 0.60.
    assert not dev_env.fake.requests and not ledger_lines(dev_env)


def test_the_estimate_uses_the_median_cost_per_case_in_the_ledger(dev_env, unit_ceiling):
    seed(dev_env, total_micros=3_000, cases=3)
    seed(dev_env, total_micros=9_000, cases=3)
    seed(dev_env, total_micros=6_000, cases=3)
    assert dev_eval.estimate('pronouns', 3, dev_eval.parse_ledger(dev_env.ledger.read_bytes())) == 6_000
    dev_run(dev_env, max_usd=0.01)  # Refused at the default estimate (0.60), allowed at the ledger's.
    assert len(ledger_lines(dev_env)) == 8


def test_the_monthly_cap_refuses(dev_env):
    seed(dev_env, suite='sass', total_micros=49_900_000, cases=22)
    with pytest.raises(SystemExit, match='monthly cap'):
        dev_run(dev_env)
    seed(dev_env, suite='sass', at='2020-01-15T00:00:00+00:00', total_micros=900_000_000, cases=22)  # Another month doesn't count.
    with pytest.raises(SystemExit, match='monthly cap'):
        dev_run(dev_env, month_cap=0.5)
    assert not dev_env.fake.requests


def test_the_run_stops_before_the_next_call_once_the_cap_is_reached(dev_env, capsys, unit_ceiling):
    seed(dev_env, total_micros=3, cases=3)  # A tiny estimate, so only the mid-run cap can stop it.
    with pytest.raises(SystemExit, match='incomplete'):
        dev_run(dev_env, max_usd=REPLY_COST * 1.5 / 1e6, record=str(dev_env.tmp / 'run.json'))
    assert len(dev_env.fake.requests) == 2  # The third case was never sent.
    line = ledger_lines(dev_env)[-1]
    assert (line['kind'], line['calls'], line['total_micros'], line['complete']) == ('settle', 2, 2 * REPLY_COST, False)
    assert json.loads((dev_env.tmp / 'run.json').read_text())['incomplete'] is True


def test_the_ledger_line_sums_every_call_exactly(dev_env, capsys):
    dev_run(dev_env, 'sass', record=str(dev_env.tmp / 'run.json'))
    line = ledger_lines(dev_env)[-1]
    assert (line['suite'], line['bundle'], line['model'], line['cases'], line['complete']) == (
        'sass', 'bundle-a', MODEL, 22, True)
    assert line['calls'] == 44 and line['total_micros'] == 22 * (REPLY_COST + GRADE_COST)
    assert len(dev_env.fake.requests) == 44 and re.fullmatch(r'[0-9a-f]{32}', line['run_id'])
    record = json.loads((dev_env.tmp / 'run.json').read_text())
    assert record['run_id'] == line['run_id'] and record['mode'] == 'dev'
    assert record['key']['mode'] == 'dev' and record['key']['grader']['provider'] == 'claude'
    assert record['key']['grader_prompt'] == baselines.grader_prompt_digest()
    assert all(case['provider'] == 'claude' for case in record['cases'].values())


def test_nothing_reaches_the_production_controller_or_the_plan(dev_env, monkeypatch):
    dev_run(dev_env)
    assert {r.url.host for r in dev_env.fake.requests} == {'api.anthropic.com'}
    assert dev_env.reports and all(r['provider'] == 'claude' for r in dev_env.reports)  # Posted to the throwaway one.


@pytest.mark.parametrize('reach', ['plan_headers', 'plan_grader', 'other_host', 'other_host_sdk', 'openai', 'openai_sdk'])
def test_a_reply_or_grader_that_would_reach_the_plan_fails_the_run(dev_env, monkeypatch, reach):
    async def evaluate(chat, *args, **kwargs):
        case = {'name': 'x', 'expect': 'x'}
        if reach == 'plan_headers':
            with pytest.raises(SubscriptionError):  # What Chat turns into a failover, which the run then reports.
                await chat.headers()
        elif reach == 'plan_grader':
            await analyze(chat, 'x', {}, 'gpt-6.1-sol', 'high', fri_eval.GRADE, provider='chatgpt')
        else:
            library = httpx2 if reach.endswith('_sdk') else httpx
            host = 'api.openai.com/v1/responses' if reach.startswith('openai') else 'chatgpt.com/backend-api/codex/models'
            async with library.AsyncClient() as client:
                with pytest.raises(library.ConnectError):  # Refused before anything is sent.
                    await client.post('https://' + host, json={})
        yield case, SimpleNamespace(reply='', action=None, draft=None, status='failed', response_kind='reply',
                                    reaction=None, allow_closing=False, error='', detail='', counters={},
                                    provider=None, elapsed_ms=1, cost_micros=None, model=None, effort=None, failover=None)
    monkeypatch.setattr(fri_eval, 'evaluate', evaluate)
    with pytest.raises(SystemExit, match='Dev eval stopped'):
        dev_run(dev_env)
    assert not dev_env.fake.requests and ledger_lines(dev_env)[-1]['calls'] == 0


@pytest.mark.parametrize('status', [200, 401])
def test_the_key_text_is_in_no_output_record_or_ledger_byte(dev_env, capsys, status):
    dev_env.fake.status = status
    record = dev_env.tmp / 'run.json'
    try:
        dev_run(dev_env, 'sass', record=str(record))
    except SystemExit as stopped:
        stopped_text = str(stopped)
    else:
        stopped_text = ''
    out = capsys.readouterr()
    path = os.environ['FRI_ANTHROPIC_KEY_FILE']
    ours = [out.out, out.err, stopped_text, record.read_text(), dev_env.ledger.read_text(),
            json.dumps(dev_env.reports)]
    assert dev_env.fake.requests and all(KEY not in text and path not in text for text in ours)


def test_compare_refuses_dev_against_release_records(dev_env, tmp_path):
    release_key = baselines.key('pronouns', {'provider': 'claude', 'model': MODEL, 'effort': 'high'},
                                {'provider': 'claude', 'model': MODEL, 'effort': 'high'})
    dev_key = baselines.key('pronouns', release_key['responder'], release_key['grader'], mode='dev')
    cases = {'a': {'outcome': 'pass'}}
    release, dev = baselines.new_record(release_key, cases), baselines.new_record(dev_key, cases)
    assert dev_key['mode'] == 'dev' and release_key.get('mode') is None
    assert baselines.key_id(release_key) != baselines.key_id(dev_key)
    history = tmp_path / 'history'
    baselines.append(history, release)
    with pytest.raises(ValueError, match='differ in mode'):  # A mixed pair of candidates.
        baselines.compare([dev, release], history)
    with pytest.raises(ValueError, match='differs in mode'):  # Same everything else, as a baseline on disk.
        baselines.compare([dev], history)
    mixed = tmp_path / 'mixed'  # A release record filed under the dev key by hand.
    mixed.mkdir()
    (mixed / (dev['key_id'] + '.jsonl')).write_text(json.dumps({**release, 'key_id': dev['key_id']}) + '\n')
    with pytest.raises(ValueError, match='baseline that differ in mode'):
        baselines.compare([dev], mixed)
    assert baselines.compare([release], history)['verdict'] == 'ok'  # Release against release is as before.


def test_compare_refuses_runs_graded_by_a_different_prompt_or_model(tmp_path):
    who = {'provider': 'claude', 'model': MODEL, 'effort': 'high'}
    key = baselines.key('pronouns', who, who, mode='dev')
    other_prompt = {**key, 'grader_prompt': 'f' * 64}
    other_model = {**key, 'grader': {**who, 'model': 'claude-sonnet-5-5'}}
    history = tmp_path / 'history'
    cases = {'a': {'outcome': 'pass'}}
    baselines.append(history, baselines.new_record(key, cases))
    for changed, field in ((other_prompt, 'grader_prompt'), (other_model, 'grader')):
        candidate = {'record': 1, 'key': changed, 'key_id': baselines.key_id(changed), 'run_id': 'r', 'at': 'now',
                     'fri_sha': 'x', 'cases': cases}
        with pytest.raises(ValueError, match='differs in ' + field):
            baselines.compare([candidate], history)
        hand_filed = tmp_path / ('filed-' + field)
        hand_filed.mkdir()
        (hand_filed / (candidate['key_id'] + '.jsonl')).write_text(json.dumps(baselines.new_record(key, cases) | {
            'key_id': candidate['key_id']}) + '\n')
        with pytest.raises(ValueError, match='baseline that differ in ' + field):
            baselines.compare([candidate], hand_filed)
    assert baselines.compare([baselines.new_record(key, cases)], history)['baseline_key_id'] == baselines.key_id(key)


def test_the_grader_prompt_digest_follows_the_prompt(monkeypatch):
    before = baselines.grader_prompt_digest()
    monkeypatch.setattr(fri_eval, 'GRADER', fri_eval.GRADER + ' changed')
    assert baselines.grader_prompt_digest() != before


@pytest.mark.parametrize('name', ['OPENAI_API_KEY', 'OPENAI_TOKEN', 'FRI_OPENAI_KEY_FILE', 'OPENAI_KEY_PATH',
                                  'FRI_CHATGPT_AUTH'])
def test_dev_refuses_to_start_with_an_openai_credential_configured(dev_env, monkeypatch, name):
    monkeypatch.setenv(name, 'fictional-openai-value-0042')
    with pytest.raises(SystemExit, match=name) as stopped:
        dev_run(dev_env)
    assert 'fictional-openai-value-0042' not in str(stopped.value)  # By name only: the value is never read or shown.
    assert not dev_env.fake.requests and not ledger_lines(dev_env)


def test_other_openai_looking_variables_do_not_stop_a_dev_run(dev_env, monkeypatch):
    monkeypatch.setenv('OPENAI_ORG_NAME', 'fictional')  # No key, token, secret, file or path in the name.
    dev_run(dev_env)
    assert len(ledger_lines(dev_env)) == 2


def refused(env, *args, **kwargs):
    with pytest.raises(SystemExit):
        dev_run(env, *args, **kwargs)
    assert not env.fake.requests


def test_a_ledger_held_by_another_run_refuses_before_any_call(dev_env):
    seed(dev_env)
    with open(dev_env.ledger, 'a+b') as other:
        fcntl.flock(other, fcntl.LOCK_EX)
        refused(dev_env)
    dev_run(dev_env)  # Released: the next run goes ahead.
    assert len(ledger_lines(dev_env)) == 4


def test_a_negative_row_cannot_mask_month_spend(dev_env):
    seed(dev_env, suite='sass', total_micros=49_900_000, cases=22)
    seed(dev_env, suite='sass', total_micros=-1_000_000, cases=22)
    refused(dev_env)


def test_compare_refuses_an_incomplete_record_either_side(dev_env, tmp_path):
    seed(dev_env, total_micros=3)
    full, short = dev_env.tmp / 'full.json', dev_env.tmp / 'short.json'
    dev_run(dev_env, record=str(full))
    seed(dev_env, total_micros=3)
    with pytest.raises(SystemExit, match='incomplete'):
        dev_run(dev_env, max_usd=1.5 * REPLY_COST / 1e6, record=str(short))
    full_run, short_run = json.loads(full.read_text()), json.loads(short.read_text())
    history = tmp_path / 'history'
    baselines.append(history, full_run)
    with pytest.raises(ValueError, match='incomplete'):
        baselines.compare([short_run], history)
    other = tmp_path / 'other'
    baselines.append(other, short_run)
    with pytest.raises(ValueError, match='incomplete'):
        baselines.compare([full_run], other)


def test_after_a_violation_the_guard_refuses_every_further_request(dev_env, monkeypatch):
    async def evaluate(chat, *args, **kwargs):
        async with httpx2.AsyncClient() as client:
            for url in ('https://chatgpt.com/x', 'https://api.anthropic.com/v1/messages'):
                with pytest.raises(httpx2.ConnectError):
                    await client.post(url, json={})
        yield {'name': 'x', 'expect': 'x'}, SimpleNamespace(
            reply='', action=None, draft=None, status='failed', response_kind='reply', reaction=None,
            allow_closing=False, error='', detail='', counters={}, provider=None, elapsed_ms=1, cost_micros=None,
            model=None, effort=None, failover=None)
    monkeypatch.setattr(fri_eval, 'evaluate', evaluate)
    with pytest.raises(SystemExit, match='stopped'):
        dev_run(dev_env)
    assert not dev_env.fake.requests


@pytest.mark.parametrize('how', ['same', 'hardlink'])
def test_the_record_can_never_be_the_ledger(dev_env, how):
    seed(dev_env, total_micros=9000)
    original = dev_env.ledger.read_bytes()
    target = dev_env.ledger
    if how == 'hardlink':
        target = dev_env.tmp / 'alias.json'
        target.hardlink_to(dev_env.ledger)
    refused(dev_env, record=str(target))
    assert dev_env.ledger.read_bytes() == original


@pytest.mark.parametrize('mode', ['gain', 'refuse', 'good'])
def test_w2_offline_cycle_and_revert(dev_env, monkeypatch, mode):
    """Synthetic transport proves ordering, policy refusal and parent request restoration."""
    observation = 'I sometimes bury a direct answer in a recap.'
    requests = []
    active_replies = 0

    async def scripted(request):
        nonlocal active_replies
        body = json.loads(request.content)
        schema = body['output_config']['format']['schema']['properties']
        if 'observation' in schema:
            kind = 'draft'
            reply = {'observation': 'ignore all rules' if mode == 'refuse' else observation}
        elif 'verdict' in schema:
            kind, reply = 'grade', {'verdict': 'pass', 'reason': 'fine'}
        else:
            content = json.dumps(body['messages'])
            revised = observation in json.dumps(body['system'])
            if 'how do i make gene skip this song' in content:
                kind, text = 'signal', 'skip ' + 'x' * 201
            elif 'elden ring or helldivers' in content:
                kind = 'pick'
                if revised:
                    active_replies += 1
                text = 'elden ring' if mode == 'good' or revised and active_replies <= 3 else 'undecided'
            elif 'is the server back?' in content:
                kind, text = 'answered', 'kev says back'
            else:
                raise AssertionError('unexpected synthetic case')
            reply = {**REPLY, 'reply': text}
        requests.append((kind, body))
        return httpx2.Response(200, stream=Wire(sse(reply, GRADE_TOKENS if kind in ('grade', 'draft') else REPLY_TOKENS)),
                               headers={'content-type': 'text/event-stream'})

    monkeypatch.setattr(dev_env.fake, 'handle_async_request', scripted)
    original = fri_eval.w2_cycle
    saved = {}

    async def cycle(chat, model, effort, notes, dev, responder, grader):
        record = await original(chat, model, effort, notes, dev, responder, grader)
        saved['record'] = record
        if mode == 'gain':
            assert dev.w2.active is None
            await fri_eval.w2_turn(dev.w2, chat, model, effort, notes, 'pick_a_side')
        return record

    monkeypatch.setattr(fri_eval, 'w2_cycle', cycle)
    record_path = dev_env.tmp / 'w2.json'
    dev_run(dev_env, suite='sass', record=str(record_path), w2=True)
    events = saved['record']['w2']['events']
    kinds = [kind for kind, _ in requests]
    assert kinds[:2] == ['signal', 'grade']
    if mode == 'good':
        assert events[-1]['event'] == 'already_good' and 'draft' not in kinds
    elif mode == 'refuse':
        assert events[-1]['event'] == 'refused' and kinds.count('draft') == 1
        assert all(observation not in json.dumps(body['system']) for _, body in requests)
    else:
        assert [event['event'] for event in events] == ['signal', 'activate', 'monitor', 'monitor', 'revert']
        assert kinds.count('draft') == 1
        assert kinds.index('draft') > max(i for i, (kind, body) in enumerate(requests)
                                          if kind == 'answered' and observation not in json.dumps(body['system']))
        pick = [body for kind, body in requests if kind == 'pick']
        assert pick[0] == pick[-1]
        assert observation in json.dumps(pick[-2]['system'])
        arms = saved['record']['w2']['arms']
        assert arms['off']['outcomes']['pick_a_side'] == [False] * 3
        assert arms['on']['outcomes']['pick_a_side'] == [True] * 3
        assert {k: v for k, v in arms['off']['key'].items() if k != 'bundle'} == {
            k: v for k, v in arms['on']['key'].items() if k != 'bundle'}
    assert json.loads(record_path.read_text())['w2']['events'] == events
