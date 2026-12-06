"""The store-maintenance entry point and the fenced store read (fri #478, round 3, B4): no fenced read runs while a pass is in
flight. Threading events only: no process signals."""

import asyncio
import threading
import time

import pytest

from fri.kernel import epochs

# --- B4: no fenced read runs while a pass is in flight --------------------------------------------------------------------

def test_a_fenced_read_started_while_a_pass_is_in_flight_waits_for_it(source):
    from fri.kernel.fenced import fenced_store_read
    rows = ['old']
    entered, finish = threading.Event(), threading.Event()

    def run():
        entered.set()
        assert finish.wait(5)

    async def go(when):
        maintenance = asyncio.create_task(epochs.store_maintenance(run))
        await asyncio.to_thread(entered.wait, 5)
        if when == 'after':
            rows[:] = ['new']  # the pass has committed; its worker has not returned
        attempts = []

        async def read():
            attempts.append(1)
            return list(rows)

        reader = asyncio.create_task(fenced_store_read(read, lambda value: []))
        await asyncio.sleep(0.05)
        waiting = list(attempts)  # while the pass is still in flight
        rows[:] = ['new']
        finish.set()
        await maintenance
        result, _ = await reader
        return waiting, result, len(attempts)

    for when in ('before', 'after'):
        entered.clear()
        finish.clear()
        rows[:] = ['old']
        assert asyncio.run(go(when)) == ([], ['new'], 1), when


def test_a_fenced_read_in_flight_when_a_pass_starts_retries_and_then_waits(source):
    from fri.kernel.fenced import fenced_store_read
    rows = ['old']
    entered, finish = threading.Event(), threading.Event()

    def run():
        entered.set()
        assert finish.wait(5)
        rows[:] = ['new']

    async def go():
        attempts, gate = [], asyncio.Event()

        async def read():
            attempts.append(1)
            if len(attempts) == 1:
                await gate.wait()  # the first attempt is in flight when the pass starts
            return list(rows)

        reader = asyncio.create_task(fenced_store_read(read, lambda value: []))
        await asyncio.sleep(0.01)
        maintenance = asyncio.create_task(epochs.store_maintenance(run))
        await asyncio.to_thread(entered.wait, 5)
        gate.set()
        await asyncio.sleep(0.05)
        during = len(attempts)  # its counter moved, so it retries, but not into the pass
        finish.set()
        await maintenance
        result, _ = await reader
        return during, result, len(attempts)

    assert asyncio.run(go()) == (1, ['new'], 2)


def test_a_pass_that_never_ends_gives_the_reader_a_bounded_stale(source, monkeypatch):
    from fri.kernel import fenced
    from fri.kernel.fenced import fenced_store_read
    monkeypatch.setattr(fenced, 'PASS_WAIT', 0.1)
    entered, finish = threading.Event(), threading.Event()

    def run():
        entered.set()
        assert finish.wait(5)

    async def go():
        maintenance = asyncio.create_task(epochs.store_maintenance(run))
        await asyncio.to_thread(entered.wait, 5)
        attempts = []

        async def read():
            attempts.append(1)
            return 1

        started = time.monotonic()
        with pytest.raises(epochs.Stale) as stale:
            await fenced_store_read(read, lambda value: [])
        took = time.monotonic() - started
        finish.set()
        await maintenance
        return stale.value.refs, attempts, took

    refs, attempts, took = asyncio.run(go())
    assert refs == frozenset() and attempts == [] and took < 2


def test_a_pass_raises_the_count_while_it_runs_and_lowers_it_however_it_ends(source):
    entered, finish = threading.Event(), threading.Event()

    def run():
        entered.set()
        assert finish.wait(5)

    def fails():
        raise RuntimeError('x')

    async def go():
        assert epochs.maintenance_in_flight() == 0
        task = asyncio.create_task(epochs.store_maintenance(run))
        await asyncio.to_thread(entered.wait, 5)
        assert epochs.maintenance_in_flight() == 1
        task.cancel()
        await asyncio.sleep(0.02)
        finish.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert epochs.maintenance_in_flight() == 0  # cancelled
        with pytest.raises(RuntimeError):
            await epochs.store_maintenance(fails)
        assert epochs.maintenance_in_flight() == 0  # failed

    asyncio.run(go())


# --- should-fix: a worker's failure during a cancellation is logged by its type ------------------------------------------

def test_a_worker_failure_during_a_cancellation_is_logged_by_its_type_and_the_cancellation_propagates(source, caplog):
    import logging
    entered, finish = threading.Event(), threading.Event()

    def run():
        entered.set()
        assert finish.wait(5)
        raise OSError('a secret detail')

    async def go():
        task = asyncio.create_task(epochs.store_maintenance(run))
        await asyncio.to_thread(entered.wait, 5)
        task.cancel()
        await asyncio.sleep(0.02)
        finish.set()
        with pytest.raises(asyncio.CancelledError):
            await task

    with caplog.at_level(logging.WARNING):
        asyncio.run(go())
    assert any('OSError' in r.getMessage() for r in caplog.records)
    assert not any('secret detail' in r.getMessage() for r in caplog.records)
