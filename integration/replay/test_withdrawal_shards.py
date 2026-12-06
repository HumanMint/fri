"""Shard and merge the withdrawal matrix without running it."""
import json

import pytest

from replay import withdrawal as w


@pytest.mark.parametrize('n', range(1, 5))
def test_partition_covers_every_unit_once(n):
    units = w.unit_list(liveness=True)
    shards = [[unit for pos, unit in enumerate(units) if pos % n == i] for i in range(n)]
    assert sum(map(len, shards)) == len(units)
    assert sorted((tag, sim.scenario.name if sim else '', kind or '') for shard in shards for tag, sim, kind in shard) == sorted(
        (tag, sim.scenario.name if sim else '', kind or '') for tag, sim, kind in units)


def test_merge_rejects_identity_duplicates_and_missing(tmp_path, monkeypatch):
    monkeypatch.setattr(w, 'unit_list', lambda *args: [('liveness', None, None)])
    first = w.fresh('a', 'b', 'c')
    first['liveness'] = {'case': {'held': True}}
    first['units'] = ['liveness']
    path = tmp_path/'one.json'
    path.write_text(json.dumps(first))
    other = tmp_path/'two.json'
    second = json.loads(path.read_text())
    second['fri_sha'] = 'other'
    other.write_text(json.dumps(second))
    with pytest.raises(ValueError, match='mixed'):
        w.merge([path, other])
    second['fri_sha'] = 'a'
    second['liveness']['case']['held'] = False
    other.write_text(json.dumps(second))
    with pytest.raises(ValueError, match='conflicting'):
        w.merge([path, other])
    first['units'] = []
    path.write_text(json.dumps(first))
    with pytest.raises(ValueError, match='missing unit'):
        w.merge([path])


def test_shards_merge_to_single_run(tmp_path, monkeypatch):
    monkeypatch.setattr(w, 'count', lambda sim: {'steps': 1, 'checkpoints': 1, 'born': (0, 0), 'reference': []})
    monkeypatch.setattr(w, 'slices', lambda *args: [])
    monkeypatch.setattr(w, 'enumerate_points', lambda *args: [{'k': 0, 'outcome': 'held', 'phase': 'x'}])
    options = dict(names=['wd_single_reply'], kinds=['delete', 'edit'], mutants=())
    one = w.fresh('a', 'b', 'c')
    w.run(one, tmp_path/'all.json', **options)
    paths = []
    for index in range(2):
        path = tmp_path/f'{index}.json'
        w.run(w.fresh('a', 'b', 'c'), path, shard=(index, 2), **options)
        assert str(tmp_path) not in path.read_text()
        paths.append(path)
    merged = w.merge(paths, **options, liveness=False)
    assert w.baseline(w.output(merged)) == w.baseline(json.loads((tmp_path/'all.json').read_text()))


def test_covered_zero_and_missing_mutant_units_are_detected():
    from replay.withdrawal_compare import differences

    state = w.output(w.fresh('a', 'b', 'c'))
    state['mutant_runs'] = {'mutant': {'scenario': {'kind': {'step': []}}}}
    reference = w.baseline(state)
    coverage = {'fri_sha': 'a', 'controller_commit': 'b', 'controller_digest': 'c',
                'mutant_runs': {'mutant': {'scenario': {'kind': {'step': []}}}}}
    assert differences(state, reference, coverage) == []
    state['mutant_runs']['mutant']['scenario']['kind']['step'] = [3]
    assert differences(state, reference, coverage) == ['mutant/mutant/scenario/kind/step']
    del state['mutant_runs']['mutant']['scenario']['kind']['step']
    assert differences(state, reference, coverage) == ['mutant/mutant/scenario/kind/step']
    state['mutant_runs']['mutant']['scenario']['kind']['step'] = []
    state['mutant_runs']['mutant']['scenario']['kind']['checkpoint'] = [4]
    assert differences(state, reference, coverage) == []


def test_artifact_rejects_absolute_paths():
    from replay.withdrawal_artifact import check

    check({'controller:/chat/turn/check@1': '/chat/turn'})
    with pytest.raises(ValueError, match='absolute filesystem path'):
        check({'error': 'output at /home/example/private'})
