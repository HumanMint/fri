"""integration/shard.py: n shards together run every collected test exactly once."""
import os
import subprocess
import sys
from pathlib import Path

PLUGIN_DIR = Path(__file__).resolve().parents[1] / 'integration'


def collected(tmp_path, shard, **extra):
    env = {**os.environ, 'PYTHONPATH': str(PLUGIN_DIR), 'FRI_SHARD': shard, **extra}
    result = subprocess.run(
        [sys.executable, '-m', 'pytest', '-q', '-p', 'no:cacheprovider', '-p', 'shard', '--collect-only',
         str(tmp_path)], capture_output=True, text=True, env=env, cwd=tmp_path)
    return result, {line for line in result.stdout.splitlines() if '::' in line}


def test_shards_partition_the_collected_tests(tmp_path):
    (tmp_path / 'test_a.py').write_text('\n'.join(f'def test_a{i}(): pass' for i in range(7)))
    (tmp_path / 'test_b.py').write_text('\n'.join(f'def test_b{i}(): pass' for i in range(4)))
    _, everything = collected(tmp_path, '')
    assert len(everything) == 11
    shards = [collected(tmp_path, f'{i}/3')[1] for i in range(3)]
    assert set().union(*shards) == everything
    assert sum(len(s) for s in shards) == len(everything)
    assert all(shards)


def test_timed_tests_run_only_in_the_alone_share(tmp_path):
    names = ['test_the_loop_keeps_turning_here', *(f'test_a{i}' for i in range(5))]
    (tmp_path / 'test_a.py').write_text('\n'.join(f'def {name}(): pass' for name in names))
    shares = [collected(tmp_path, shard)[1] for shard in ('alone', '0/2', '1/2')]
    assert shares[0] == {'test_a.py::test_the_loop_keeps_turning_here'}
    assert sorted(test for share in shares for test in share) == sorted(f'test_a.py::{name}' for name in names)


def test_state_shards_keep_a_test_with_a_timed_name(tmp_path):
    names = ['test_a_long_word_is_scanned_in_linear_time_for_topics', *(f'test_a{i}' for i in range(5))]
    path = tmp_path / 'integration/state/test_a.py'
    path.parent.mkdir(parents=True)
    path.write_text('\n'.join(f'def {name}(): pass' for name in names))
    shares = [collected(tmp_path, shard)[1] for shard in ('0/2', '1/2')]
    everything = sorted(f'integration/state/test_a.py::{name}' for name in names)
    assert sorted(test for share in shares for test in share) == everything


def test_shards_do_not_depend_on_the_collection_order(tmp_path):
    (tmp_path / 'test_a.py').write_text(
        "import pytest\n\n@pytest.mark.parametrize('word', set('abcdefgh'))\ndef test_a(word): pass\n")
    shares = [collected(tmp_path, f'{i}/3', PYTHONHASHSEED=str(i + 1))[1] for i in range(3)]
    assert sorted(test for share in shares for test in share) == [f'test_a.py::test_a[{word}]' for word in 'abcdefgh']


def test_a_bad_shard_is_an_error_not_a_full_or_empty_run(tmp_path):
    (tmp_path / 'test_a.py').write_text('def test_a(): pass\n')
    for bad in ('3/3', '-1/3', '1', 'a/b', '0/0'):
        result, ids = collected(tmp_path, bad)
        assert result.returncode != 0 and not ids, bad
