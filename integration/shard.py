"""Runs one share of the collected tests: `FRI_STATE_SHARD=i/n` keeps every n-th test from the i-th, in collection
order, and deselects the rest. Every shard collects the same list, so the n shards together run each test exactly
once. Per test rather than per file, so a slow file is spread across shards. Unset or empty runs everything."""
import os
import time

import pytest

_SHARD = None


def pytest_configure(config):
    global _SHARD
    os.environ.pop('PYTEST_ADDOPTS', None)  # Experiment only: already read; pytest runs started by tests must not inherit it.
    spec = os.environ.get('FRI_STATE_SHARD', '')
    if not spec:
        return
    try:
        index, count = (int(part) for part in spec.split('/'))
    except ValueError:
        index = count = 0
    if not 0 <= index < count:
        raise pytest.UsageError(f'FRI_STATE_SHARD must be i/n with 0 <= i < n, not {spec!r}')
    _SHARD = index, count


def pytest_collection_modifyitems(config, items):
    if _SHARD is None:
        return
    index, count = _SHARD
    config.hook.pytest_deselected(items=[item for position, item in enumerate(items) if position % count != index])
    items[:] = [item for position, item in enumerate(items) if position % count == index]


def pytest_report_collectionfinish(config):
    return f'measure: collected at {time.time():.3f}'  # Experiment only.
