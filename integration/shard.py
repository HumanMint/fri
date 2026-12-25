"""Runs one share of the collected tests: `FRI_SHARD=i/n` keeps every n-th test from the i-th, in collection
order, and deselects the rest. Every shard collects the same list, so the n shards together run each test exactly
once. Per test rather than per file, so a slow file is spread across shards. Unit and integration shards leave out
the tests in ALONE, which `FRI_SHARD=alone` runs; state shards keep all of theirs. Unset or empty runs everything."""
import os

import pytest

# These measure real time or must start a process within seconds, so nothing may run beside them. State shards have a
# runner each, so their timed tests already run alone and stay in the shards.
ALONE = (
    'test_the_loop_keeps_turning_', 'test_stopping_the_controller_frees_a_parked_poll_at_once',
    'test_a_ten_person_turn_stays_light', 'test_a_long_message_costs_linear_time',
    'test_a_private_name_with_runs_of_spaces_is_scanned_in_linear_time', 'test_a_long_word_is_scanned_in_linear_time',
    'test_a_summary_past_its_bound_is_unavailable_', 'test_main_signal_finishes_call_and_chat_cleanup',
    'test_runner_process_signals_unwind_client_and_engine', 'test_a_long_separator_run_is_crossed_once',
)
_SHARD = None


def pytest_configure(config):
    global _SHARD
    spec = os.environ.get('FRI_SHARD', '')
    if not spec:
        return
    if spec == 'alone':
        _SHARD = spec
        return
    try:
        index, count = (int(part) for part in spec.split('/'))
    except ValueError:
        index = count = 0
    if not 0 <= index < count:
        raise pytest.UsageError(f'FRI_SHARD must be alone or i/n with 0 <= i < n, not {spec!r}')
    _SHARD = index, count


def _timed(item):
    return item.name.startswith(ALONE) and not item.nodeid.startswith('integration/state/')


def pytest_collection_modifyitems(config, items):
    if _SHARD is None:
        return
    if _SHARD == 'alone':
        kept = [item for item in items if _timed(item)]
    else:
        index, count = _SHARD
        kept = [item for item in items if not _timed(item)][index::count]
    config.hook.pytest_deselected(items=[item for item in items if item not in kept])
    items[:] = kept
