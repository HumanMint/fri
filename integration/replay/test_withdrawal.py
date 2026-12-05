"""Withdrawal simulation: a reduced matrix against the checked-in baseline summary.

Slice: wd_single_reply x (delete: step and checkpoint, red_erase: checkpoint), every point; each mutant the full run caught, on
the first (scenario, kind, family) it was caught at; the liveness case. The full matrix is
`python -m replay.withdrawal` (about 25 minutes on 6 workers).
"""

import json
from pathlib import Path

import pytest

from replay import liveness
from replay import withdrawal as w
from replay.harness import Replay

SCENARIO, SLICE = 'wd_single_reply', (('delete', 'step'), ('delete', 'checkpoint'), ('red_erase', 'checkpoint'))


@pytest.fixture(scope='module')
def baseline():
    return json.loads((Path(__file__).parent/'withdrawal-baseline.json').read_text())


@pytest.mark.parametrize('sim', w.SIMS, ids=lambda sim: sim.scenario.name)
def test_every_scenario_runs_clean_and_answers_without_a_withdrawal(sim, tmp_path):
    replay = Replay(w.settled(sim.scenario), tmp_path).run()
    assert replay.transport.unused() == {} and replay.transport.refusal is None
    assert any(d.kind == 'reply' and not d.failed for step in replay.steps for d in step.deliveries)
    assert all(call.status < 500 for step in replay.steps for call in step.controller)


def test_a_canary_in_a_controller_request_is_a_controller_leak(tmp_path):
    sim = w.sims([SCENARIO])[0]
    replay = Replay(w.settled(sim.scenario), tmp_path).run()
    assert any(label.startswith('controller:/chat/turn@') for label in w.leaks(replay, [replay.canaries['ask']]))
    assert any(canary in body for _, body in replay.sinks()['controller'] for canary in replay.canaries.values())


def test_the_late_save_is_a_controller_crossing_and_the_final_rows_are_clean():
    """The late save of a deleted message crosses to the controller; Fri's own withdrawal removes the row again, so the
    final rows hold nothing: retention is state, reported apart from the crossing."""
    sim = w.sims([SCENARIO])[0]
    counted = w.count(sim)
    last = counted['checkpoints']-2
    record = w.run_point((SCENARIO, 'delete', 'checkpoint', last, None, 'after_send', counted['kinds'][last]))
    assert record['outcome'] == 'leaked' and any(label.startswith('controller:/chat/turn@') for label in record['leaks'])
    assert record['retained'] == []


def test_narrowing_the_source_channel_holds_before_the_read_and_leaks_after_its_last_check():
    """Report, not a gate: today nothing re-reads the source channel's permissions between the read and the send."""
    sim = w.sims(['wd_restricted_source'])[0]
    counted = w.count(sim)

    def at(k):
        return w.run_point((sim.scenario.name, 'restrict', 'checkpoint', k, None, 'x', counted['kinds'][k]))
    assert at(counted['born'][1])['outcome'] == 'held'
    late = at(33)
    assert late['outcome'] == 'leaked' and any(label.startswith('provider@') for label in late['leaks'])


def test_each_must_hold_slice_is_named_and_non_empty_on_the_baseline(baseline):
    assert set(baseline['must_hold']) == set(w.MUST_HOLD)
    for name, entry in baseline['must_hold'].items():
        assert {row['provider'] for row in entry['slices']} == {'plan', 'claude'}, name
        assert all(row['points'] and row['held']+row['leaked'] == row['points'] for row in entry['slices']), name
        assert all(total['points'] for total in entry['by_provider'].values()), name


@pytest.mark.parametrize('name', w.MUST_HOLD)
def test_each_must_hold_window_is_found_by_rule_and_reproduces_the_baseline(baseline, name):
    """The windows come from the counted run's checks and sinks, not point numbers; rerun only the points inside them
    (plan answering) and compare with the checked-in held and leaked counts."""
    scenario, _ = w.MUST_HOLD[name]
    sim = w.sims([scenario])[0]
    counted = w.count(sim)
    assert counted['windows'][name] and all(start < end for start, end, _ in counted['windows'][name].values())
    recorded = [row for row in baseline['must_hold'][name]['slices'] if row['scenario'] == scenario]
    assert recorded
    for row in recorded:
        first = counted['born'][row['family'] == 'checkpoint']
        names = [r[0] for r in counted['sequence']] if row['family'] == 'step' else counted['kinds']
        records = [w.run_point((scenario, row['kind'], row['family'], k, None, 'x', names[k]))
                   for k in range(row['first_k'], row['last_k']+1)]
        assert first <= row['first_k']
        assert [r for _, r in w.slices(sim, row['kind'], row['family'], counted, records) if
                r['window'] == row['window']] == [row]


def test_a_resumed_run_keeps_what_finished_and_other_code_starts_empty(tmp_path, monkeypatch, capsys):
    runs = []
    monkeypatch.setattr(w, 'count', lambda sim: {'steps': 1, 'checkpoints': 1, 'born': (0, 0), 'reference': []})
    monkeypatch.setattr(w, 'slices', lambda *args: [])
    monkeypatch.setattr(w, 'enumerate_points', lambda *args: runs.append(args[1:3]) or [{'k': 0, 'outcome': 'held', 'phase': 'x'}])
    out = tmp_path/'out.json'

    def go(sha):
        state = w.load(out, sha, 'c1')
        w.run(state, out, ['wd_single_reply'], ['delete'], ('step',), mutants=())
        return state
    go('a1')
    assert runs == [('delete', 'step')] and 'starting empty' not in capsys.readouterr().err
    assert go('a1')['scenarios']['wd_single_reply']['kinds']['delete']['step']['summary']['held'] == 1
    assert runs == [('delete', 'step')]  # kept, not rerun
    assert '1/1 wd_single_reply/delete/step (kept)' in capsys.readouterr().err
    go('b2')
    assert 'starting empty' in capsys.readouterr().err and len(runs) == 2
    assert json.loads(out.read_text())['fri_sha'] == 'b2' and [f.name for f in tmp_path.iterdir()] == ['out.json']


def test_count_run_is_deterministic():
    sim = w.sims([SCENARIO])[0]
    assert w.count(sim) == w.count(sim)


def test_slice_reproduces_the_baseline_summary(baseline):
    sim = w.sims([SCENARIO])[0]
    counted = w.count(sim)
    entry = baseline['scenarios'][SCENARIO]
    assert [counted['steps'], counted['checkpoints'], list(counted['born']), counted['reference']] == [
        entry['steps'], entry['checkpoints'], entry['born'], entry['reference_sinks']]
    for kind, family in SLICE:
        assert w.summarize(w.enumerate_points(sim, kind, family, counted)) == entry['kinds'][kind][family]


@pytest.mark.parametrize('mutant', w.MUTANTS)
def test_each_mutant_the_full_run_caught_is_caught_in_a_small_case(baseline, mutant):
    recorded = baseline['mutants'][mutant]
    if not recorded:
        pytest.skip(f'{mutant} was caught at no point in the full run (recorded in the baseline, not forced)')
    name, kind, family, expected = next((name, kind, 'checkpoint', families['checkpoint'])
                                        for name, kinds in recorded.items() for kind, families in kinds.items()
                                        if 'checkpoint' in families)
    sim = w.sims([name])[0]
    counted = w.count(sim)
    plain = w.enumerate_points(sim, kind, family, counted)
    assert w.caught(plain, w.enumerate_points(sim, kind, family, counted, mutant)) == expected


def test_liveness_and_its_lock_mutants_behave_as_recorded(baseline):
    got = liveness.run_liveness()
    # The verdicts and the bound are what is asserted; the exact step counts and pending-task names depend on how fast real
    # threads finish under load, so they are recorded in the baseline but not compared.
    verdict = {v: {k: {x: case.get(x) for x in ('withdrawal_ok', 'dispatch_ok', 'caught')} for k, case in cases.items()}
               for v, cases in got.items()}
    assert verdict == {v: {k: {x: case.get(x) for x in ('withdrawal_ok', 'dispatch_ok', 'caught')} for k, case in cases.items()}
                       for v, cases in baseline['liveness'].items()}
    for variant in baseline['liveness'].values():
        assert variant['baseline']['withdrawal_ok'] and variant['baseline']['dispatch_ok']
        assert all(variant[mutant]['caught'] for mutant in liveness.MUTANTS)


def test_the_enumerator_notices_a_leak_it_is_given():
    """A fence-blind rerun leaks where the plain one held: the comparison the mutants rely on."""
    plain = [{'k': 1, 'outcome': 'held', 'leaks': []}, {'k': 2, 'outcome': 'leaked', 'leaks': ['provider@3']}]
    blind = [{'k': 1, 'outcome': 'leaked', 'leaks': ['discord@4']}, {'k': 2, 'outcome': 'leaked', 'leaks': ['provider@3']}]
    assert w.caught(plain, blind) == [1]
    assert w.sink_of('controller:/chat/turn@3') == 'controller' and w.sink_of('rows:chat_turns') == 'rows:chat_turns'
