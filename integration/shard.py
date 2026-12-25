"""Runs one share of the collected tests: `FRI_SHARD=i/n` keeps every n-th test from the i-th, by sorted test id, and
deselects the rest. Every shard collects the same ids, in any order, so the n shards together run each test exactly
once. Per test rather than per file, so a slow file is spread across shards. Unit and integration shards leave out
the tests in ALONE, which `FRI_SHARD=alone` runs; state shards keep all of theirs. Unset or empty runs everything."""
import os

import pytest

# A test runs alone, with nothing beside it, when it has a limit under one second, asserts a measured time, or must
# start a process within seconds. State shards have a runner each, so their timed tests already run alone.
ALONE = (
    'test_the_loop_keeps_turning_', 'test_stopping_the_controller_frees_a_parked_poll_at_once',
    'test_a_ten_person_turn_stays_light', 'test_a_long_message_costs_linear_time',
    'test_a_private_name_with_runs_of_spaces_is_scanned_in_linear_time', 'test_a_long_word_is_scanned_in_linear_time',
    'test_a_summary_past_its_bound_is_unavailable_', 'test_main_signal_finishes_call_and_chat_cleanup',
    'test_runner_process_signals_unwind_client_and_engine', 'test_a_long_separator_run_is_crossed_once',
    'test_engine_deadline_does_not_cancel_accepted_final_send_or_duplicate_late_price',
    'test_absolute_expiry_does_not_restart_on_display_and_question_is_bilingual',
    'test_hangup_while_create_is_pending_captures_sid_and_ends_call',
    'test_r1_s1_s2_initial_publication_and_text_fallback_share_deadline',
    'test_r1_s1_timed_out_first_attempt_retries_same_nonce_before_detachment',
    'test_stalled_provider_is_bounded_without_retry',
    'test_stalled_media_download_is_bounded_and_creates_no_partial_file',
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
        share = {item.nodeid for item in items if _timed(item)}
    else:
        index, count = _SHARD
        share = set(sorted({item.nodeid for item in items if not _timed(item)})[index::count])
    config.hook.pytest_deselected(items=[item for item in items if item.nodeid not in share])
    items[:] = [item for item in items if item.nodeid in share]
