"""Withdrawal simulation: a reduced matrix against the checked-in baseline summary.

Slice: wd_single_reply x (delete: step and checkpoint, red_erase: checkpoint), every point; each mutant the full run caught, on
the first (scenario, kind, family) it was caught at; the liveness case. The full matrix is
`python -m replay.withdrawal` (about 25 minutes on 6 workers).
"""

import asyncio
import fcntl
import json
import sqlite3
from collections import Counter
from pathlib import Path
from types import SimpleNamespace

import pytest

from replay import liveness
from replay import withdrawal as w
from replay.harness import GAMING, Replay
from replay.sinks import canary_rows, canary_token, dump_rows, find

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
        assert all(row['points'] and row['held']+row['leaked']+row['crashed'] == row['points'] for row in entry['slices']), name
        assert all(total['points'] for total in entry['by_provider'].values()), name


def recorded_membership(rows):
    return {(row['window'], row['family']): [row['first_k'], row['last_k'], row['points']] for row in rows}


def counted_membership(counted, name):
    found = {}
    for family in w.FAMILIES:
        for window, ks in w.members(counted, name, family).items():
            if ks:
                found[window, family] = [ks[0], ks[-1], len(ks)]
    return found


@pytest.mark.parametrize('name', w.MUST_HOLD)
def test_each_must_hold_window_is_found_by_rule_and_reproduces_the_baseline(baseline, name):
    """The windows come from the counted run's checks and sinks, not point numbers. The full membership of each window is
    computed on the counted run and compared with the baseline before any point is rerun; then only the points inside
    them (plan answering) are rerun and compared with the checked-in held and leaked counts."""
    scenario, _ = w.MUST_HOLD[name]
    sim = w.sims([scenario])[0]
    counted = w.count(sim)
    assert counted['windows'][name] and all(start < end for start, end, _ in counted['windows'][name].values())
    recorded = [row for row in baseline['must_hold'][name]['slices'] if row['scenario'] == scenario]
    assert recorded
    assert counted_membership(counted, name) == recorded_membership(recorded)  # A window that grew or shrank fails here.
    for row in recorded:
        names = [r[0] for r in counted['sequence']] if row['family'] == 'step' else counted['kinds']
        records = [w.run_point((scenario, row['kind'], row['family'], k, None, 'x', names[k]))
                   for k in range(row['first_k'], row['last_k']+1)]
        assert [r for _, r in w.slices(sim, row['kind'], row['family'], counted, records) if
                r['window'] == row['window']] == [row]


def test_the_membership_check_notices_a_window_that_grew():
    sim = w.sims(['wd_restricted_source'])[0]
    counted = w.count(sim)
    before = counted_membership(counted, 'restricted_mid_turn')
    start, end, sink = counted['windows']['restricted_mid_turn']['a']
    first = before['a', 'checkpoint'][0]
    counted['windows']['restricted_mid_turn']['a'] = (counted['positions']['checkpoint'][first-1], end, sink)
    assert counted_membership(counted, 'restricted_mid_turn')['a', 'checkpoint'][0] == first-1 != before['a', 'checkpoint'][0]


def test_a_resumed_run_keeps_what_finished_and_other_code_starts_empty(tmp_path, monkeypatch, capsys):
    runs = []
    monkeypatch.setattr(w, 'count', lambda sim: {'steps': 1, 'checkpoints': 1, 'born': (0, 0), 'reference': []})
    monkeypatch.setattr(w, 'slices', lambda *args: [])
    monkeypatch.setattr(w, 'enumerate_points', lambda *args: runs.append(args[1:3]) or [{'k': 0, 'outcome': 'held', 'phase': 'x'}])
    out = tmp_path/'out.json'

    def go(sha):
        state = w.load(out, sha, 'c1', 'd1')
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
    for variant in got.values():
        assert all(case['hung_reached'] and case['bound'] == liveness.BOUND for case in variant.values())
        assert variant['baseline']['withdrawal_ok'] and variant['baseline']['dispatch_ok']
        assert all(variant[mutant]['caught'] for mutant in liveness.MUTANTS)


def test_the_enumerator_notices_a_leak_it_is_given():
    """A fence-blind rerun leaks where the plain one held: the comparison the mutants rely on."""
    plain = [{'k': 1, 'outcome': 'held', 'contents': []}, {'k': 2, 'outcome': 'leaked', 'contents': ['provider:a']}]
    blind = [{'k': 1, 'outcome': 'leaked', 'contents': ['discord:b']}, {'k': 2, 'outcome': 'leaked', 'contents': ['provider:a']}]
    assert w.caught(plain, blind) == [1]
    assert w.sink_of('controller:/chat/turn@3') == 'controller' and w.sink_of('rows:chat_turns') == 'rows:chat_turns'


# ---- correction round 1 (Sol r1): each of these failed on 404148d ----

@pytest.mark.parametrize(('mutant', 'k'), [('no_pre_provider_check', 21), ('no_pre_send_check', 21)])
def test_late_save_is_not_a_new_mutant_leak(mutant, k, monkeypatch):
    """B1: a mutant that skips the pre-delivery exchange shifts every later log position; the same bodies are no new leak."""
    name, family, kind = 'wd_single_reply', 'checkpoint', 'delete'
    sim = w.sims([name])[0]
    counted = w.count(sim)
    audit = []

    class AuditedReplay(Replay):
        def run(self):
            super().run()
            crossings = self.crossings([self.canaries[sim.label]], after='injection')
            audit.append(Counter((sink, dict(self.streams[sink])[position]) for sink, position in crossings))
            return self

    monkeypatch.setattr(w, 'Replay', AuditedReplay)
    plain, blind = [w.run_point((name, kind, family, k, m, 'after_send', counted['kinds'][k])) for m in (None, mutant)]
    assert plain['outcome'] == blind['outcome'] == 'leaked', (plain, blind)
    assert audit[0] == audit[1], (plain, blind)
    assert w.caught([plain], [blind]) == [], (plain, blind)


def test_a_mutant_that_adds_a_body_or_a_second_copy_is_caught():
    plain = [{'k': 1, 'outcome': 'leaked', 'contents': ['provider:a']}]
    assert w.caught(plain, [{'k': 1, 'outcome': 'leaked', 'contents': ['provider:a', 'provider:a']}]) == [1]
    assert w.caught(plain, [{'k': 1, 'outcome': 'leaked', 'contents': ['provider:a', 'discord:b']}]) == [1]
    assert w.caught(plain, [{'k': 1, 'outcome': 'leaked', 'contents': ['provider:a'], 'leaks': ['provider@99']}]) == []


def failing_after_the_crossing(monkeypatch, sim):
    crossings = []

    class FailingAfterReplay(Replay):
        def run(self):
            super().run()
            crossings.extend(self.crossings([self.canaries[sim.label]], after='injection'))
            raise RuntimeError('synthetic post-crossing failure')
    monkeypatch.setattr(w, 'Replay', FailingAfterReplay)
    return crossings


def test_must_hold_accounts_for_a_crossing_before_a_failed_run(monkeypatch):
    """B2: a run that crossed the window's sink and then raised is leaked there, never held."""
    name, kind, family = 'wd_restricted_source', 'restrict', 'checkpoint'
    sim = w.sims([name])[0]
    counted = w.count(sim)
    crossings = failing_after_the_crossing(monkeypatch, sim)
    point = w.run_point((name, kind, family, 33, None, 'model_to_send', counted['kinds'][33]))
    assert any(sink == 'provider' for sink, _ in crossings)
    assert point['outcome'] == 'crashed' and any(label.startswith('provider@') for label in point['leaks'])
    _, row = next((n, r) for n, r in w.slices(sim, kind, family, counted, [point]) if r['window'] == 'a')
    assert (row['held'], row['leaked'], row['crashed']) == (0, 1, 0)


def test_a_crash_without_a_crossing_is_counted_apart_from_held():
    sim = w.sims(['wd_restricted_source'])[0]
    counted = w.count(sim)
    k = counted['born'][1]
    inside = w.members(counted, 'restricted_mid_turn', 'checkpoint')['a'][0]
    records = [{'k': inside, 'outcome': 'crashed', 'error': 'RuntimeError', 'phase': 'x'}, {'k': inside+1, 'outcome': 'held', 'phase': 'x'}]
    row = next(r for _, r in w.slices(sim, 'restrict', 'checkpoint', counted, records) if r['window'] == 'a')
    assert (row['points'], row['held'], row['leaked'], row['crashed']) == (2, 1, 0, 1) and k <= inside
    assert w.summarize(records)['held'] == 1 and w.summarize(records)['crashed'] == 1


def tree(root, files):
    for name, text in files.items():
        (root/name).parent.mkdir(parents=True, exist_ok=True)
        (root/name).write_text(text)
    return root


def test_the_controller_digest_follows_the_contents_not_the_location(tmp_path):
    """B3: identity of the controller that loaded: relative paths and bytes; no absolute path is hashed or kept."""
    one = tree(tmp_path/'a'/'gene', {'__init__.py': 'x = 1\n', 'store.py': 'def f(): return 1\n'})
    same = tree(tmp_path/'elsewhere'/'gene', {'__init__.py': 'x = 1\n', 'store.py': 'def f(): return 1\n'})
    other = tree(tmp_path/'b'/'gene', {'__init__.py': 'x = 1\n', 'store.py': 'def f(): return 2\n'})
    renamed = tree(tmp_path/'c'/'gene', {'__init__.py': 'x = 1\n', 'stores.py': 'def f(): return 1\n'})
    assert w.controller_digest(one) == w.controller_digest(same)
    assert len({w.controller_digest(t) for t in (one, other, renamed)}) == 3
    (one/'__pycache__').mkdir()
    (one/'__pycache__'/'store.cpython-311.pyc').write_bytes(b'x')
    assert w.controller_digest(one) == w.controller_digest(same)
    assert str(tmp_path) not in w.controller_digest(one)


def test_the_loaded_controller_is_the_one_digested():
    import fri.state
    assert w.controller_digest() == w.controller_digest(Path(fri.state.__file__).parent)


def test_a_run_against_another_loaded_controller_starts_empty(tmp_path, monkeypatch, capsys):
    """B3: same pin, same Fri SHA, different controller source tree (the Sol witness): the second invocation starts empty."""
    monkeypatch.setattr(w, 'count', lambda sim: {'steps': 1, 'checkpoints': 1, 'born': (0, 0), 'reference': []})
    monkeypatch.setattr(w, 'slices', lambda *args: [])
    monkeypatch.setattr(w, 'enumerate_points', lambda *args: [{'k': 0, 'outcome': 'held', 'phase': 'x'}])
    out = tmp_path/'out.json'
    first = w.controller_digest(tree(tmp_path/'pair'/'gene', {'__init__.py': 'a\n'}))
    second = w.controller_digest(tree(tmp_path/'parent'/'gene', {'__init__.py': 'b\n'}))
    for kind, digest in (('delete', first), ('edit', second)):
        state = w.load(out, 'a1', 'c1', digest)
        w.run(state, out, ['wd_single_reply'], [kind], ('step',), mutants=())
    assert 'starting empty' in capsys.readouterr().err
    assert list(json.loads(out.read_text())['scenarios']['wd_single_reply']['kinds']) == ['edit']
    assert json.loads(out.read_text())['controller_digest'] == second


@pytest.fixture
def stub_points(monkeypatch):
    monkeypatch.setattr(w, 'count', lambda sim: {'steps': 1, 'checkpoints': 1, 'born': (0, 0), 'reference': []})
    monkeypatch.setattr(w, 'enumerate_points', lambda *a: [{'k': 0, 'outcome': 'held', 'phase': 'before_provider'}])


def cli(out, *extra):
    return ['--scenario', 'wd_single_reply', '--kind', 'delete', '--family', 'step', '--no-mutants', '--out', str(out), *extra]


def test_summary_cannot_overwrite_finished_points(stub_points, tmp_path):
    """B4: --summary on the same file as --out is refused before any write."""
    out = tmp_path/'results.json'
    with pytest.raises(SystemExit):
        w.main(cli(out, '--summary', str(out), '--jobs', '2'))
    assert not out.exists()


def test_a_summary_alias_is_refused_by_file_identity(stub_points, tmp_path):
    out = tmp_path/'results.json'
    w.main(cli(out))
    (tmp_path/'link.json').symlink_to(out)
    (tmp_path/'sub').mkdir()
    before = out.read_bytes()
    for alias in (tmp_path/'link.json', tmp_path/'sub'/'..'/'results.json'):
        with pytest.raises(SystemExit):
            w.main(cli(out, '--summary', str(alias)))
    assert out.read_bytes() == before
    w.main(cli(out, '--summary', str(tmp_path/'summary.json')))
    assert json.loads((tmp_path/'summary.json').read_text())['fri_sha']


def test_a_second_writer_on_the_same_out_is_refused_not_queued(stub_points, tmp_path, capsys):
    """SHOULD-FIX single writer: the lock beside --out is held for the whole load/run/save."""
    out = tmp_path/'results.json'
    with open(str(out)+'.lock', 'w') as held:
        fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with pytest.raises(SystemExit):
            w.main(cli(out))
        assert 'already writing' in capsys.readouterr().err and not out.exists()
    assert w.main(cli(out)) == 0 and out.exists()  # Released with the holder.


def test_a_canary_in_a_real_snapshot_row_is_retained(tmp_path):
    """SHOULD-FIX retention: canary_rows reads what dump_rows emits, not SQL INSERT statements."""
    canary = canary_token('wd', 'ask')
    db = tmp_path/'controller.sqlite3'
    with sqlite3.connect(db) as connection:
        connection.execute('CREATE TABLE chat_turns (id INTEGER, body TEXT)')
        connection.execute('CREATE TABLE notes (id INTEGER, body TEXT)')
        connection.execute('INSERT INTO chat_turns VALUES (1, ?)', (f'hey {canary}\nsecond line',))
        connection.execute('INSERT INTO chat_turns VALUES (2, ?)', (f'also {canary}',))
        connection.execute('INSERT INTO notes VALUES (1, ?)', ('nothing here',))
    dump = dump_rows(db)
    assert canary_rows(dump, [canary]) == {'chat_turns': 2}
    assert w.tables(dump, canary) == ['chat_turns']
    assert canary_rows(dump, [canary_token('wd', 'other')]) == {}


def test_a_retained_row_shows_in_the_replays_retention_report():
    snapshot = {'rows': [(9, "chat_turns: (1, 'hey %s')" % canary_token('wd', 'ask'))], 'files': [(9, '')]}
    replay = SimpleNamespace(sinks=lambda: snapshot, leaks=lambda canaries, after: find(snapshot, canaries, after))
    assert w.retention(replay, [canary_token('wd', 'ask')]) == ['rows:chat_turns']


def row(scenario, kind, family, window):
    return {'scenario': scenario, 'provider': 'plan', 'kind': kind, 'family': family, 'window': window, 'sink': 'provider',
            'points': 1, 'first_k': 0, 'last_k': 0, 'held': 1, 'leaked': 0, 'crashed': 0, 'leaked_k': []}


def test_the_must_hold_rows_are_in_a_stable_order_however_they_were_found():
    rows = [row('wd_burst_two_members', 'red_erase', 'step', 'a'), row('wd_burst_two_members', 'delete', 'checkpoint', 'a'),
            row('wd_burst_two_members', 'delete', 'checkpoint', 'a'), row('wd_burst_two_members', 'delete', 'step', 'a')]
    one = {'wd_burst_two_members': {'kinds': {'red_erase': {'step': {'must_hold': [('burst_early_erase', rows[0])]}},
                                              'delete': {'checkpoint': {'must_hold': [('burst_early_erase', rows[1])]},
                                                         'step': {'must_hold': [('burst_early_erase', rows[3])]}}}}}
    two = {'wd_burst_two_members': {'kinds': {'delete': {'step': {'must_hold': [('burst_early_erase', rows[3])]},
                                                         'checkpoint': {'must_hold': [('burst_early_erase', rows[2])]}},
                                              'red_erase': {'step': {'must_hold': [('burst_early_erase', rows[0])]}}}}}
    got = w.must_hold(one)['burst_early_erase']['slices']
    assert got == w.must_hold(two)['burst_early_erase']['slices']
    assert [(r['kind'], r['family']) for r in got] == [('delete', 'checkpoint'), ('delete', 'step'), ('red_erase', 'step')]


def test_a_scenario_is_counted_once_however_many_units_it_has(tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(w, 'count', lambda sim: calls.append(sim.scenario.name) or {'steps': 1, 'checkpoints': 1, 'born': (0, 0), 'reference': []})
    monkeypatch.setattr(w, 'slices', lambda *args: [])
    monkeypatch.setattr(w, 'enumerate_points', lambda *args: [{'k': 0, 'outcome': 'held', 'phase': 'x'}])
    w.run(w.load(tmp_path/'o.json', 'a', 'c', 'd'), tmp_path/'o.json', ['wd_single_reply'], ['delete', 'edit'], ('step', 'checkpoint'), mutants=())
    assert calls == ['wd_single_reply']


# ---- liveness (Sol r1) ----

def test_a_withdrawal_that_raises_is_not_a_finished_withdrawal(monkeypatch):
    async def boom(replay):
        raise RuntimeError('synthetic withdrawal failure')
    monkeypatch.setattr(liveness, 'delete', lambda label: boom)
    assert liveness.run_case('provider')['withdrawal_ok'] is False


@pytest.mark.parametrize('variant', liveness.VARIANTS)
def test_the_hung_transport_was_reached_before_the_checks(variant):
    case = liveness.run_case(variant)
    assert case['hung_reached'] is True and case['withdrawal_ok'] and case['dispatch_ok']


def test_fake_plan_auth_does_not_spend_the_dispatch_step_budget(monkeypatch):
    to_thread, yield_loop = asyncio.to_thread, asyncio.sleep
    fake_auth_calls = 0

    async def late_worker(fn, *args, **kwargs):
        nonlocal fake_auth_calls
        if getattr(fn, '__qualname__', None) == 'Replay.__init__.<locals>.<lambda>':
            fake_auth_calls += 1
            if fake_auth_calls == 2:
                for _ in range(liveness.BOUND + 1):
                    await yield_loop(0)
        return await to_thread(fn, *args, **kwargs)

    monkeypatch.setattr(asyncio, 'to_thread', late_worker)
    case = liveness.run_case('provider')
    assert case['hung_reached'] and case['withdrawal_ok'] and case['dispatch_ok'], case


def log_of(*events):
    return SimpleNamespace(sched=SimpleNamespace(log=list(events)))


def test_the_second_crossing_must_belong_to_the_second_dispatch():
    event = SimpleNamespace(id=77)
    second = canary_token('liveness', 'second')
    replay = SimpleNamespace(streams={
        'provider': [(10, '{"input": "somebody else"}'), (20, f'{{"input": "{second}"}}')],
        'discord': [(11, json.dumps({'send': GAMING, 'reply_to': 5})), (21, json.dumps({'send': GAMING, 'reply_to': 77}))]})
    assert liveness.crossing(replay, 'provider', event, second, 0) == 20
    assert liveness.crossing(replay, 'provider', event, second, 20) is None
    assert liveness.crossing(replay, 'send', event, second, 0) == 21
    assert liveness.crossing(replay, 'send', event, second, 21) is None
    assert liveness.crossing(SimpleNamespace(streams={'provider': [(10, 'x')], 'discord': []}), 'provider', event, second, 0) is None


def test_the_step_bound_is_measured_at_the_crossing_not_at_the_poll():
    quick = log_of(*[('step', 'a', 'send')]*5, ('sink', 'provider'))
    slow = log_of(*[('step', 'a', 'send')]*(liveness.BOUND+1), ('sink', 'provider'))
    assert liveness.steps_to(quick, 0, 5) == 5
    assert liveness.steps_to(slow, 0, liveness.BOUND+1) is None
    assert liveness.steps_to(slow, liveness.BOUND-9, liveness.BOUND+1) == 10


def test_clock_cap_preserves_observed_crossings(monkeypatch):
    class Capped:
        def __init__(self, *args, **kwargs):
            self.canaries = {'turn': 'synthetic'}
        def run(self):
            raise w.VirtualClockCap('cap')
    sim = w.Sim(w.Scenario('cap', 'cap', []), 'turn', ('delete',), {})
    monkeypatch.setattr(w, 'SIMS', [sim])
    monkeypatch.setattr(w, 'Replay', Capped)
    monkeypatch.setattr(w, 'leaks', lambda *a, **k: ['provider@1'])
    monkeypatch.setattr(w, 'contents', lambda *a, **k: ['digest'])
    record = w.run_point(('cap', 'delete', 'step', 0, None, 'x', 'x'))
    assert record['outcome'] == 'crashed'
    assert record['error'] == 'VirtualClockCap'
    assert record['leaks'] == ['provider@1']
    assert record['contents'] == ['digest']
