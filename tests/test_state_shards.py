"""integration/shard.py: n shards together run every collected test exactly once."""
import importlib.util
import random
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

PLUGIN = Path(__file__).resolve().parents[1] / 'integration/shard.py'


def share(monkeypatch, shard, ids):
    """The ids that FRI_SHARD=shard keeps, through the hooks pytest calls in a new process."""
    monkeypatch.setenv('FRI_SHARD', shard)
    spec = importlib.util.spec_from_file_location('shard_under_test', PLUGIN)
    plugin = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(plugin)
    config = Mock()
    items = [SimpleNamespace(nodeid=nodeid, name=nodeid.split('::')[1]) for nodeid in ids]
    plugin.pytest_configure(config)
    plugin.pytest_collection_modifyitems(config, items)
    kept = [item.nodeid for item in items]
    if shard:
        left_out = [item.nodeid for item in config.hook.pytest_deselected.call_args.kwargs['items']]
        assert sorted(kept + left_out) == sorted(ids)
    return kept


def test_shards_run_every_test_once_in_any_collection_order(monkeypatch):
    ids = [f'tests/test_{name}.py::test_a[{i}]' for name in 'ab' for i in range(6)]
    assert share(monkeypatch, '', ids) == ids
    shares = [share(monkeypatch, f'{i}/3', random.Random(i).sample(ids, len(ids))) for i in range(3)]
    assert sorted(test for part in shares for test in part) == ids
    assert [len(part) for part in shares] == [4, 4, 4]


def test_timed_tests_run_only_in_the_alone_share(monkeypatch):
    timed = 'tests/test_a.py::test_the_loop_keeps_turning_here'
    ids = [timed, *(f'tests/test_a.py::test_a{i}' for i in range(5))]
    assert share(monkeypatch, 'alone', ids) == [timed]
    assert sorted(share(monkeypatch, '0/2', ids) + share(monkeypatch, '1/2', ids)) == sorted(ids[1:])


def test_state_shards_keep_a_test_with_a_timed_name(monkeypatch):
    ids = ['integration/state/test_a.py::test_a_long_word_is_scanned_in_linear_time_for_topics',
           *(f'integration/state/test_a.py::test_a{i}' for i in range(5))]
    assert sorted(share(monkeypatch, '0/2', ids) + share(monkeypatch, '1/2', ids)) == sorted(ids)


@pytest.mark.parametrize('bad', ['3/3', '-1/3', '1', 'a/b', '0/0'])
def test_a_bad_shard_is_an_error_not_a_full_or_empty_run(monkeypatch, bad):
    with pytest.raises(pytest.UsageError, match='FRI_SHARD'):
        share(monkeypatch, bad, ['tests/test_a.py::test_a'])
