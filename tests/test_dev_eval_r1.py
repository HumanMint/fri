"""Round 1 corrections for the dev eval (fri #455): each test is a reviewer's witness or has its meaning.
Fake keys and fake transports only; the real network is denied by the dev_env fixture."""
# ruff: noqa: F401, F811  (fixtures imported from test_dev_eval are used by name)

import asyncio
import fcntl
import json
import os
import signal
import sys
from types import ModuleType, SimpleNamespace

import httpx2
import pytest
from test_dev_eval import (  # noqa: F401
    GRADE_COST,
    GRADE_TOKENS,
    MODEL,
    REPLY,
    REPLY_COST,
    REPLY_TOKENS,
    Wire,
    dev_env,
    dev_run,
    ledger_lines,
    no_ambient_controller,
    seed,
    sse,
)

from fri import fri_agent_model, fri_eval
from fri.evals import baselines
from fri.evals import dev as dev_eval

REAL_START = dev_eval.start_controller


def refused(env, *args, **kwargs):
    with pytest.raises(SystemExit):
        dev_run(env, *args, **kwargs)
    assert not env.fake.requests


# --- 1. one ledger lock ---------------------------------------------------------------------------------

def test_a_ledger_held_by_another_run_refuses_before_any_call(dev_env):
    seed(dev_env)
    with open(dev_env.ledger, 'a+b') as other:
        fcntl.flock(other, fcntl.LOCK_EX)
        refused(dev_env)
    dev_run(dev_env)  # Released: the next run goes ahead.
    assert len(ledger_lines(dev_env)) == 2


def test_a_ledger_that_cannot_be_appended_refuses_before_any_call(dev_env):
    dev_env.ledger.mkdir()  # A directory can't be opened for append by anyone, root included (a mode bit can't stop root).
    refused(dev_env)


def test_an_unterminated_last_row_stays_parseable(dev_env):
    seed(dev_env, total_micros=9000)
    dev_env.ledger.write_bytes(dev_env.ledger.read_bytes().rstrip(b'\n'))
    dev_run(dev_env)
    assert [row['total_micros'] for row in ledger_lines(dev_env)] == [9000, 3 * REPLY_COST]


def test_no_empty_ledger_is_left_when_the_controller_cannot_start(dev_env, monkeypatch):
    def broken(root):
        raise SystemExit('Gene is not prepared')
    monkeypatch.setattr(dev_eval, 'start_controller', broken)
    refused(dev_env)
    assert not dev_env.ledger.exists()


# --- 2. validation --------------------------------------------------------------------------------------

GOOD = {'at': '2026-12-05T10:00:00+00:00', 'suite': 'pronouns', 'total_micros': 5, 'cases': 3, 'complete': True}


@pytest.mark.parametrize('row', [
    [1], {**GOOD, 'total_micros': '90'}, {**GOOD, 'total_micros': -1}, {**GOOD, 'total_micros': True},
    {**GOOD, 'total_micros': None}, {**GOOD, 'cases': 0}, {**GOOD, 'cases': True}, {**GOOD, 'cases': 'x'},
    {**GOOD, 'at': '2026-12-05T10:00:00'}, {**GOOD, 'at': 5}, {**GOOD, 'at': 'yesterday'}])
def test_a_malformed_ledger_row_refuses_cleanly(dev_env, row):
    dev_env.ledger.write_text(json.dumps(row) + '\n')
    refused(dev_env)


def test_an_unreadable_ledger_refuses_cleanly(dev_env):
    dev_env.ledger.write_bytes(b'\xff\xfe not text\n')
    refused(dev_env)


def test_a_negative_row_cannot_mask_month_spend(dev_env):
    seed(dev_env, suite='sass', total_micros=49_900_000, cases=22)
    seed(dev_env, suite='sass', total_micros=-1_000_000, cases=22)
    refused(dev_env)


@pytest.mark.parametrize('limit', [{'max_usd': float('nan')}, {'month_cap': float('inf')}, {'max_usd': 0},
                                   {'month_cap': -1}, {'max_usd': float('inf')}])
def test_a_bad_limit_refuses_cleanly(dev_env, limit):
    refused(dev_env, **limit)


# --- 3. what counts as history --------------------------------------------------------------------------

def test_an_aborted_run_does_not_make_the_next_estimate_free(dev_env):
    dev_env.fake.status = 401
    dev_run(dev_env)
    assert ledger_lines(dev_env)[-1]['complete'] is False
    dev_env.fake.status = 200
    dev_env.fake.requests.clear()
    with pytest.raises(SystemExit, match='over --max-usd'):
        dev_run(dev_env, max_usd=0.01)
    assert not dev_env.fake.requests


def test_a_run_that_finishes_exactly_at_the_cap_is_complete(dev_env):
    seed(dev_env, total_micros=3)
    dev_run(dev_env, max_usd=3 * REPLY_COST / 1e6, record=str(dev_env.tmp / 'run.json'))
    assert len(dev_env.fake.requests) == 3 and ledger_lines(dev_env)[-1]['complete'] is True
    assert 'incomplete' not in json.loads((dev_env.tmp / 'run.json').read_text())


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


# --- 4. spend the ledger would miss ---------------------------------------------------------------------

@pytest.mark.parametrize('which', ['reply', 'grader'])
def test_usage_seen_before_a_stream_failure_is_counted_once(dev_env, monkeypatch, which):
    real = dev_env.fake.handle_async_request

    class Cut(httpx2.AsyncByteStream):
        async def __aiter__(self):
            tokens = GRADE_TOKENS if which == 'grader' else REPLY_TOKENS
            body = {'verdict': 'pass', 'reason': 'fine'} if which == 'grader' else REPLY
            yield sse(body, tokens).split('event: message_stop')[0].encode()
            raise httpx2.ReadError('scripted interruption after usage')

    async def reply(request):
        graded = 'verdict' in json.loads(request.content)['output_config']['format']['schema']['properties']
        if graded == (which == 'grader'):
            dev_env.fake.requests.append(request)
            return httpx2.Response(200, stream=Cut(), headers={'content-type': 'text/event-stream'})
        return await real(request)
    monkeypatch.setattr(dev_env.fake, 'handle_async_request', reply)
    try:
        dev_run(dev_env, 'sass' if which == 'grader' else 'pronouns')
    except SystemExit:
        pass  # The run may stop here; what matters is what it recorded.
    row = ledger_lines(dev_env)[-1]
    cut = [r for r in dev_env.fake.requests
           if ('verdict' in json.loads(r.content)['output_config']['format']['schema']['properties']) == (which == 'grader')]
    cost = GRADE_COST if which == 'grader' else REPLY_COST
    assert row['calls'] == len(dev_env.fake.requests) and row['total_micros'] >= len(cut) * cost
    assert row['total_micros'] == sum(
        GRADE_COST if 'verdict' in json.loads(r.content)['output_config']['format']['schema']['properties']
        else REPLY_COST for r in dev_env.fake.requests)
    assert row['complete'] is False


def test_a_response_with_no_usage_stops_the_run(dev_env, monkeypatch):
    async def silent(request):
        dev_env.fake.requests.append(request)
        return httpx2.Response(200, stream=Wire(''), headers={'content-type': 'text/event-stream'})
    monkeypatch.setattr(dev_env.fake, 'handle_async_request', silent)
    with pytest.raises(SystemExit, match='usage'):
        dev_run(dev_env)
    assert len(dev_env.fake.requests) == 1 and ledger_lines(dev_env)[-1]['complete'] is False


def test_the_sdk_grader_survives_an_interrupted_wire_stream(tmp_path, monkeypatch):
    import anthropic
    key = tmp_path / 'fake-key'
    key.write_text('fixture-only-claude-key')
    monkeypatch.setenv('FRI_ANTHROPIC_KEY_FILE', str(key))

    class Cut(httpx2.AsyncByteStream):
        async def __aiter__(self):
            start = {'type': 'message_start', 'message': {
                'id': 'msg_1', 'type': 'message', 'role': 'assistant', 'model': MODEL, 'content': [],
                'stop_reason': None, 'stop_sequence': None, 'usage': {'input_tokens': 60, 'output_tokens': 1}}}
            yield ('event: message_start\ndata: ' + json.dumps(start) + '\n\n').encode()
            raise httpx2.ReadError('fixture interrupted')

    def http_client(**kwargs):
        return httpx2.AsyncClient(transport=httpx2.MockTransport(
            lambda request: httpx2.Response(200, stream=Cut(), headers={'content-type': 'text/event-stream'})), **kwargs)
    monkeypatch.setattr(anthropic, 'DefaultAsyncHttpxClient', http_client)
    result = asyncio.run(fri_agent_model.analyze(
        SimpleNamespace(latched=lambda: None), 'Grade this fictional response.', {}, 'gpt-6.1-sol', 'high',
        fri_agent_model.obj({'verdict': fri_agent_model.STRING}), provider='claude'))
    assert result[2] in {'failed', 'incomplete', 'interrupted'}


def test_a_dated_snapshot_of_a_priced_model_is_priced_and_an_unknown_model_refused_before_dispatch(dev_env, monkeypatch):
    real = dev_env.fake.handle_async_request

    async def dated(request):
        model = json.loads(request.content)['model']
        text = sse({'verdict': 'pass', 'reason': 'fine'}, GRADE_TOKENS).replace(MODEL, model)
        if model == MODEL:
            return await real(request)
        dev_env.fake.requests.append(request)
        return httpx2.Response(200, stream=Wire(text), headers={'content-type': 'text/event-stream'})
    monkeypatch.setattr(dev_env.fake, 'handle_async_request', dated)
    dev_run(dev_env, 'sass', grader={'model': MODEL + '-20261101'})
    row = ledger_lines(dev_env)[-1]
    assert row['total_micros'] == 22 * (REPLY_COST + GRADE_COST) and row['complete'] is True
    dev_env.fake.requests.clear()
    refused(dev_env, 'sass', grader={'model': 'claude-unpriced-9'})


def test_sigterm_settles_the_run_as_incomplete_and_keeps_measured_usage(dev_env, monkeypatch):
    real = dev_env.fake.handle_async_request

    async def terminate_on_second(request):
        if dev_env.fake.requests:
            os.kill(os.getpid(), signal.SIGTERM)
            await asyncio.sleep(1)
        return await real(request)
    monkeypatch.setattr(dev_env.fake, 'handle_async_request', terminate_on_second)
    with pytest.raises(SystemExit):
        dev_run(dev_env)
    row = ledger_lines(dev_env)[-1]
    assert row['total_micros'] == REPLY_COST and row['complete'] is False


# --- 5. month headroom ----------------------------------------------------------------------------------

def test_the_midrun_cap_is_the_months_remaining_headroom(dev_env):
    seed(dev_env, total_micros=3)
    seed(dev_env, suite='sass', total_micros=49_999_000, cases=22)
    with pytest.raises(SystemExit, match='incomplete'):
        dev_run(dev_env)
    row = ledger_lines(dev_env)[-1]
    assert len(dev_env.fake.requests) == 2 and row['total_micros'] == 2 * REPLY_COST and not row['complete']


# --- 6. suites ------------------------------------------------------------------------------------------

def test_dev_accepts_only_suites_that_reach_no_search_or_server_tools(dev_env):
    assert dev_eval.DEV_SUITES == ('voice', 'controls', 'diagnosis', 'settings', 'pronouns', 'foundation', 'endings',
                                   'images', 'image-sharing', 'image-sharing-detailed', 'requests', 'loops', 'times',
                                   'memory', 'recall', 'stills', 'sass', 'friend', 'model-text')
    with pytest.raises(SystemExit, match='continuity'):
        dev_run(dev_env, 'continuity')
    assert not dev_env.fake.requests


# --- 7. egress ------------------------------------------------------------------------------------------

@pytest.mark.parametrize('name', ['CHATGPT_ACCESS_TOKEN', 'CHATGPT_AUTH_FILE', 'FRI_CHATGPT_SESSION'])
def test_chatgpt_credential_names_refuse_the_start(dev_env, monkeypatch, name):
    monkeypatch.setenv(name, 'fictional')
    with pytest.raises(SystemExit, match=name):
        dev_run(dev_env)
    assert not dev_env.fake.requests


def test_the_controller_name_never_reaches_the_sdk_transport(dev_env, monkeypatch):
    monkeypatch.setenv('ANTHROPIC_BASE_URL', 'http://controller.dev')
    with pytest.raises(SystemExit):
        dev_run(dev_env)
    assert not dev_env.fake.requests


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


# --- 8. grader identity ---------------------------------------------------------------------------------

def test_compare_refuses_runs_graded_under_a_different_shared_wrapper(dev_env, monkeypatch):
    records = []
    for n in range(2):
        path = dev_env.tmp / f'run-{n}.json'
        dev_run(dev_env, 'sass', record=str(path))
        records.append(json.loads(path.read_text()))
        monkeypatch.setattr(fri_agent_model, 'BOUNDARY', fri_agent_model.BOUNDARY + '\nUse explicit evidence.')
    history = dev_env.tmp / 'history'
    baselines.append(history, records[0])
    with pytest.raises(ValueError, match='grader_prompt'):
        baselines.compare([records[1]], history)


def test_the_grader_digest_keys_each_prompt_by_module_and_attribute(monkeypatch):
    before = baselines.grader_prompt_digest()
    monkeypatch.setattr(fri_eval, 'GRADER', 'x')
    assert baselines.grader_prompt_digest() != before
    monkeypatch.setattr(fri_eval, 'JUDGE', 'x', raising=False)
    assert baselines.grader_prompt_digest() != before


# --- 9. record path -------------------------------------------------------------------------------------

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


# --- 10. controller provenance --------------------------------------------------------------------------

def test_a_gene_that_is_not_the_pinned_checkout_is_refused(dev_env, tmp_path, monkeypatch):
    hits = []

    def wrong_app(settings):
        hits.append(settings)
    fake_config, fake_api = ModuleType('gene.config'), ModuleType('gene.api')
    fake_config.Settings, fake_api.create_app = lambda *args, **kwargs: None, wrong_app
    for module in (ModuleType('gene'), fake_config, fake_api):
        monkeypatch.setitem(sys.modules, module.__name__, module)
    with pytest.raises(SystemExit, match='pinned'):
        REAL_START(tmp_path)
    assert not hits
