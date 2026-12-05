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


def run(responder=PLAN, cases=None, grader=PLAN, bundle=None, suite='sass', metrics=None):
    names = [f'case_{i}' for i in range(22)]
    outcomes = {n: {'outcome': 'pass'} for n in names} | {n: {'outcome': o} for n, o in (cases or {}).items()}
    return b.new_record(b.key(suite, responder, grader, bundle), outcomes, metrics=metrics)


def runs(count, **kw):
    return [run(**kw) for _ in range(count)]


def seed(tmp_path, records):
    for record in records:
        b.append(tmp_path, record)
    return tmp_path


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


# --- the 2026-11-30 case and the other comparison rules -----------------------------------------------

def test_a_chatgpt_baseline_is_refused_for_an_opus_candidate(tmp_path):
    seed(tmp_path, runs(5, cases={'case_0': 'fail'}))  # Five ChatGPT sass runs at 21/22.
    result = b.compare(runs(3, responder=OPUS), tmp_path)
    assert result['verdict'] == 'no-baseline'
    assert result['near_keys'][0]['differs'] == ['responder']
    assert any('differs in: responder' in reason for reason in result['reasons'])


def test_same_key_history_is_used(tmp_path):
    seed(tmp_path, runs(5))
    result = b.compare(runs(3), tmp_path)
    assert result['verdict'] == 'ok' and result['baseline_key_id'] == result['candidate_key_id']


def test_unresolved_is_never_a_miss(tmp_path):
    seed(tmp_path, runs(5))
    # Two of 22 cases unresolved (9 %): scaled pass count is still 22, and no stable case failed.
    flaky = {'case_0': 'unresolved', 'case_1': 'unresolved'}
    assert b.compare(runs(3, cases=flaky), tmp_path)['verdict'] == 'ok'
    # More than 10 % unresolved: no verdict either way.
    many = {f'case_{i}': 'unresolved' for i in range(5)}
    result = b.compare(runs(3, cases=many), tmp_path)
    assert result['verdict'] == 'inconclusive' and result['unresolved_rate'] > 0.1


def test_flaky_is_computed_not_listed(tmp_path):
    history = [run(cases={'case_0': 'fail' if i % 2 else 'pass', 'case_1': 'unresolved'}) for i in range(6)]
    stats = b.case_stats(history)
    assert stats['case_0'] == {'runs': 6, 'rate': 0.5, 'flaky': True, 'stable': False}
    assert stats['case_1']['runs'] == 0 and not stats['case_1']['flaky']  # Unresolved runs don't count.
    assert not b.case_stats(history[:4])['case_0']['flaky']  # Under five runs.
    only_last_ten = [run(cases={'case_0': 'fail'}) for _ in range(5)] + runs(10)
    assert b.case_stats(only_last_ten)['case_0']['rate'] == 1


def test_a_stable_case_failing_in_two_of_three_runs_regresses(tmp_path):
    seed(tmp_path, runs(5))
    broke = [run(cases={'case_0': 'fail'}), run(cases={'case_0': 'fail'}), run()]
    result = b.compare(broke, tmp_path)
    assert result['verdict'] == 'regressed' and result['reasons'] == ['case:case_0 (stable at 100%) failed in 2 of 3 runs']
    one = [run(cases={'case_0': 'fail'}), run(), run()]
    assert b.compare(one, tmp_path)['verdict'] == 'ok'
    # A case that is not stable (flaky) never trips the rule.
    seed(tmp_path, [run(cases={'case_5': 'fail'}) for _ in range(3)])
    assert not [r for r in b.compare([run(cases={'case_5': 'fail'})] * 2 + [run()], tmp_path)['reasons']
                if r.startswith('case:case_5')]


def test_mean_pass_count_below_the_history_band_regresses(tmp_path):
    seed(tmp_path, runs(5))  # Zero variance: the band is at least one case.
    two_down = {'case_1': 'fail', 'case_2': 'fail'}
    result = b.compare(runs(3, cases=two_down), tmp_path)
    assert result['verdict'] == 'regressed'
    assert any(r.startswith('mean pass count 20.0') for r in result['reasons'])
    assert b.compare(runs(3, cases={'case_1': 'fail'}), tmp_path)['pass_count']['floor'] == 21  # 22 - 1: not below


def test_a_noisy_history_widens_the_band(tmp_path):
    seed(tmp_path, [run(cases={f'case_{i}': 'fail' for i in range(n)}) for n in (0, 4, 0, 4, 0)])
    # Counts 22, 18, 22, 18, 22: mean 20.4, sd 2.2, floor 16.0. Eighteen passes (cases that are flaky in the
    # history anyway); a zero-variance history would have called that a regression.
    assert b.compare(runs(3, cases={f'case_{i}': 'fail' for i in range(4)}), tmp_path)['verdict'] == 'ok'


# --- metrics -------------------------------------------------------------------------------------------

SPEC = {'dash': {'direction': 'higher', 'min_delta': 0.05}, 'length': {'direction': 'both', 'min_delta': 0}}


def with_metrics(values, count=3):
    return [run(metrics=values) for _ in range(count)]


def test_a_metric_with_no_history_variance_still_has_a_minimum_band(tmp_path):
    seed(tmp_path, with_metrics({'dash': 0.10}, 5))
    small = b.compare(with_metrics({'dash': 0.13}), tmp_path, metrics=SPEC)
    assert small['verdict'] == 'ok' and small['metrics']['dash']['band'] == 0.05  # Inside min_delta.
    big = b.compare(with_metrics({'dash': 0.20}), tmp_path, metrics=SPEC)
    assert big['verdict'] == 'regressed' and big['reasons'][0].startswith('metric:dash')


def test_a_metric_only_regresses_on_its_bad_side(tmp_path):
    seed(tmp_path, with_metrics({'dash': 0.10, 'length': 100}, 5))
    better = b.compare(with_metrics({'dash': 0.0, 'length': 100}), tmp_path, metrics=SPEC)
    assert better['verdict'] == 'ok'
    for value in (60, 140):  # 'both': either side.
        assert b.compare(with_metrics({'length': value}), tmp_path, metrics=SPEC)['reasons'][0].startswith('metric:length')


def test_a_metric_gates_only_with_five_runs(tmp_path):
    seed(tmp_path, with_metrics({'dash': 0.10}, 4))
    result = b.compare(with_metrics({'dash': 0.90}), tmp_path, metrics=SPEC)
    assert result['verdict'] == 'ok' and result['metrics']['dash'] == {'candidate': 0.9, 'gated': False}


def test_metric_directions_come_from_a_fixture_file(tmp_path, monkeypatch):
    path = tmp_path / 'drift.json'
    path.write_text(json.dumps({'cases': [{'name': 'x'}], 'metrics': {'dash': 'higher', 'p90': {'direction': 'both',
                                                                                              'min_delta': 3}}}))
    monkeypatch.setattr(b, 'fixture_file', lambda suite: path)
    assert b.fixtures('drift') == [{'name': 'x'}]
    assert b.metric_specs('drift') == {'dash': {'direction': 'higher', 'min_delta': 0},
                                       'p90': {'direction': 'both', 'min_delta': 3}}


# --- varying the bundle -----------------------------------------------------------------------------------

def test_vary_bundle_compares_with_a_named_baseline_bundle(tmp_path):
    seed(tmp_path, runs(5, bundle=None))
    candidate = runs(3, bundle='digest-on')
    assert b.compare(candidate, tmp_path)['verdict'] == 'no-baseline'  # Strict by default.
    result = b.compare(candidate, tmp_path, vary=('bundle',), baseline_bundle=None)
    assert result['verdict'] == 'ok' and result['varied'] == ['bundle']
    assert result['bundles'] == {'candidate': 'digest-on', 'baseline': None}
    seed(tmp_path, runs(5, bundle='parent'))
    named = b.compare(candidate, tmp_path, vary=('bundle',), baseline_bundle='parent')
    assert named['bundles']['baseline'] == 'parent' and named['baseline_key_id'] != result['baseline_key_id']


def test_only_the_bundle_may_vary(tmp_path):
    seed(tmp_path, runs(5))
    for field in ('responder', 'grader', 'evaluator', 'fixtures', 'suite'):
        with pytest.raises(ValueError, match='only bundle'):
            b.compare(runs(3), tmp_path, vary=(field,), baseline_bundle=None)
    with pytest.raises(ValueError, match='baseline_bundle'):
        b.compare(runs(3), tmp_path, vary=('bundle',))
    with pytest.raises(ValueError, match='baseline_bundle'):
        b.compare(runs(3), tmp_path, baseline_bundle=None)
    with pytest.raises(ValueError):
        b.compare(runs(1) + runs(1, responder=OPUS), tmp_path)


def test_a_grader_difference_names_grader(tmp_path):
    seed(tmp_path, runs(5, grader=PLAN))
    result = b.compare(runs(3, grader=OPUS), tmp_path)
    assert result['verdict'] == 'no-baseline' and result['near_keys'][0]['differs'] == ['grader']


# --- history files ---------------------------------------------------------------------------------------

def test_history_is_append_only_per_key(tmp_path):
    first, second = run(), run()
    b.append(tmp_path / 'private' / 'history', first)
    before = (tmp_path / 'private' / 'history' / (first['key_id'] + '.jsonl')).read_text()
    b.append(tmp_path / 'private' / 'history', second)
    after = (tmp_path / 'private' / 'history' / (first['key_id'] + '.jsonl')).read_text()
    assert after.startswith(before) and len(after.splitlines()) == 2
    assert [r['run_id'] for r in b.load_history(tmp_path / 'private' / 'history', first['key_id'])] == [
        first['run_id'], second['run_id']]
    with pytest.raises(ValueError):
        b.append(tmp_path, {**first, 'key_id': '0' * 16})


# --- recording from fri_eval -----------------------------------------------------------------------------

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
