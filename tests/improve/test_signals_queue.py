"""Round 4 (Sol r4 on fri #479): `emit` queues and returns; one bounded queue, one worker, type-only logs."""

import asyncio
import gc
import io
import logging
import time
import traceback

import pytest

from fri.improve import signals
from fri.improve.signals import Kind, Labels, Polarity, Scope, Withdrawal, WithdrawalKind, emit
from fri.kernel import epochs
from fri.kernel.evidence import SourceRef
from fri.kernel.ids import UserId

CANARY = 'synthetic_r4_canary_phrase'
USER = UserId('1000000000000000001')


def turn(n):
    return frozenset({SourceRef('turn', str(1000 + n))})


def queue_one(n, **over):
    args = dict(labels=Labels(category='tone'), polarity=Polarity.NEG, subject=None, scope=Scope.SYSTEM,
                sources=turn(n))
    return emit(Kind.REPLY_CHECK, **{**args, **over})


def wire_with(store, switches, **over):
    signals.wire(store, collecting=lambda: True, memory_on=switches.memory_on, **over)


def capture_loop_errors():
    handled = []

    def handler(loop, context):
        handled.append(context)
        loop.default_exception_handler(context)

    asyncio.get_running_loop().set_exception_handler(handler)
    return handled


def reports(handled):
    return ''.join(f"{c.get('message')}{''.join(traceback.format_exception(c['exception'])) if 'exception' in c else ''}"
                   for c in handled)


# --- 1: a failing logging handler carries nothing ------------------------------------------------------

def run_failing_store(store, switches, handler):
    """A store raising the canary while a broken handler is on the logger; then a good signal."""
    original = logging.raiseExceptions
    state = {}

    async def scenario():
        handled = capture_loop_errors()
        good = store.commit

        async def failing(mutation):
            raise RuntimeError(CANARY)

        store.commit = failing
        wire_with(store, switches)
        signals.LOG.addHandler(handler)
        assert await queue_one(1) is not None
        await signals.flush()
        worker = signals._config.worker
        state['alive'] = not worker.done()  # the failing item didn't end the worker
        store.commit = good
        assert await queue_one(2) is not None
        await signals.flush()
        state['alive'] = state['alive'] and signals._config.worker is worker
        gc.collect()  # a dead worker's unretrieved exception would reach the handler here
        state['handled'] = handled

    try:
        logging.raiseExceptions = True
        asyncio.run(scenario())
        return state
    finally:
        logging.raiseExceptions = original
        signals.LOG.removeHandler(handler)
        handler.close()


def test_a_closed_stream_handler_shows_no_canary(store, switches, capsys, caplog):
    stream = io.StringIO()
    stream.close()
    state = run_failing_store(store, switches, logging.StreamHandler(stream))
    assert 'Logging error' in (err := capsys.readouterr().err) and CANARY not in err
    assert not state['handled'] and state['alive']
    assert len(store.rows) == 1  # the next good signal is stored
    assert CANARY not in caplog.text and all(CANARY not in repr(r.__dict__) for r in caplog.records)


def test_a_missing_directory_handler_gives_the_loop_no_canary(store, switches, tmp_path, capsys):
    handler = logging.FileHandler(tmp_path / 'missing' / 'signals.log', delay=True)
    state = run_failing_store(store, switches, handler)
    assert not state['handled'] and CANARY not in reports(state['handled']) and state['alive']
    assert CANARY not in capsys.readouterr().err and len(store.rows) == 1


# --- 2: emit never waits ---------------------------------------------------------------------------------

def drive(coro):
    """Runs a coroutine without a loop's help: it must finish at its first step, so it has no `await`."""
    try:
        coro.send(None)
    except StopIteration as done:
        return done.value
    coro.close()
    raise AssertionError('emit suspended')


@pytest.mark.parametrize('hang', ['store', 'memory'])
def test_emit_returns_at_once_while_the_store_or_memory_check_hangs(store, switches, hang):
    async def forever(*_):
        await asyncio.sleep(3600)

    async def scenario():
        wire_with(store, switches, timeout=30)
        if hang == 'store':
            store.commit = forever
        else:
            signals._config.memory_on = forever
        started = time.monotonic()
        first = drive(queue_one(1, subject=USER, scope=Scope.PUBLIC))
        second = drive(queue_one(2, subject=USER, scope=Scope.PUBLIC))
        assert first and second and time.monotonic() - started < 0.1
        await signals.shutdown(bound=0.2)

    asyncio.run(scenario())


def test_emit_with_no_running_loop_or_nothing_installed_returns_none(store, switches):
    wire_with(store, switches)
    with pytest.raises(StopIteration) as done:
        queue_one(1).send(None)  # no loop is running here
    assert done.value.value is None
    signals.unwire()
    assert drive(queue_one(1)) is None


# --- 3: a full queue drops the signal ------------------------------------------------------------------------

def test_a_full_queue_drops_the_signal_with_one_type_only_warning(store, switches, monkeypatch, caplog):
    monkeypatch.setattr(signals, 'MAXSIZE', 3)

    async def scenario():
        wire_with(store, switches)
        queued = [drive(queue_one(n)) for n in range(3)]  # the worker hasn't run: nothing drains the queue
        assert all(queued)
        with caplog.at_level(logging.DEBUG):
            assert drive(queue_one(9)) is None
        await signals.flush()

    asyncio.run(scenario())
    dropped = [r.getMessage() for r in caplog.records if 'queue full' in r.getMessage()]
    assert dropped == ['signal dropped: queue full']
    assert len(store.rows) == 3


# --- 4: the worker survives each ordinary failure ------------------------------------------------------------

def store_failing_once(store, how):
    good = store.commit

    async def commit(mutation):
        if not getattr(commit, 'spent', False):
            commit.spent = True
            if how == 'raise':
                raise RuntimeError(CANARY)
            if how == 'cancel':
                raise asyncio.CancelledError
            await asyncio.sleep(3600)  # 'hang': the per-item bound ends it
        return await good(mutation)

    store.commit = commit


@pytest.mark.parametrize('how', ['raise', 'cancel', 'hang', 'memory'])
def test_the_worker_survives_and_stores_the_next_signal(store, switches, caplog, how):
    async def scenario():
        wire_with(store, switches, timeout=0.05)
        if how == 'memory':
            spent = []

            async def memory_on(user):
                if not spent:
                    spent.append(1)
                    raise ValueError(CANARY)
                return True

            signals._config.memory_on = memory_on
        else:
            store_failing_once(store, how)
        assert await queue_one(1, subject=USER, scope=Scope.PUBLIC) is not None
        assert await queue_one(2, subject=USER, scope=Scope.PUBLIC) is not None
        await signals.flush()
        assert not signals._config.worker.done()

    with caplog.at_level(logging.DEBUG):
        asyncio.run(scenario())
    assert len(store.rows) == 1 and CANARY not in caplog.text
    name = {'raise': 'RuntimeError', 'cancel': 'CancelledError', 'hang': 'TimeoutError', 'memory': 'ValueError'}[how]
    assert f'signal not stored: {name}' in caplog.text


def test_unwire_cancels_the_worker_and_discards_what_is_queued(store, switches):
    async def scenario():
        wire_with(store, switches)
        assert await queue_one(1) is not None
        worker = signals._config.worker
        signals.unwire()
        await asyncio.sleep(0.01)
        assert worker.cancelled() and not store.rows
        assert await queue_one(2) is None  # nothing installed

    asyncio.run(scenario())


# --- 5: a withdrawal while an item is queued ---------------------------------------------------------------

def test_a_withdrawal_while_the_item_is_queued_stores_nothing(store, switches, caplog):
    source = SourceRef('turn', '1001')

    async def scenario():
        wire_with(store, switches)
        assert await queue_one(1) is not None  # queued; the worker hasn't run
        epochs._source.bump([source])
        signals.on_withdrawal(Withdrawal(WithdrawalKind.WITHDRAW_TURN, frozenset({source})))
        await signals.flush()

    with caplog.at_level(logging.DEBUG):
        asyncio.run(scenario())
    assert not store.rows and not store.mutations and 'Stale' in caplog.text


# (the memory-check-pending case is test_withdrawal_while_memory_is_pending_does_not_recreate_signal)

# --- 6: shutdown with queued and in-flight items ----------------------------------------------------------------

def test_shutdown_hands_the_loop_and_the_logs_no_canary(store, switches, caplog):
    async def stubborn(mutation):
        try:
            await asyncio.sleep(3600)
        except asyncio.CancelledError:
            try:
                await asyncio.sleep(3600)  # cleanup that the next cancel interrupts
            except asyncio.CancelledError:
                raise RuntimeError(CANARY) from None

    store.commit = stubborn
    handled = []

    async def scenario():
        handled.extend(capture_loop_errors())
        wire_with(store, switches, timeout=30)
        for n in range(3):
            assert await queue_one(n) is not None
        await asyncio.sleep(0.01)  # one item is in flight, two are queued
        # no unwire: the loop ends with the worker running, as an exiting bot would

    with caplog.at_level(logging.DEBUG):
        asyncio.run(scenario())
    assert handled == []
    assert CANARY not in caplog.text and all(CANARY not in repr(r.__dict__) for r in caplog.records)


def test_a_worker_ends_by_its_own_cancel_even_when_the_store_swallows_it(store, switches, caplog):
    seen = []

    async def swallows(mutation):
        try:
            await asyncio.sleep(3600)
        except asyncio.CancelledError:
            seen.append('swallowed')  # an ordinary exception follows, while the worker is being cancelled
            raise RuntimeError(CANARY) from None

    store.commit = swallows

    async def scenario():
        handled = capture_loop_errors()
        wire_with(store, switches, timeout=30)
        assert await queue_one(1) is not None
        await asyncio.sleep(0.01)
        worker = signals._config.worker
        signals.unwire()
        await asyncio.sleep(0.01)
        assert worker.cancelled()  # the worker's own cancel ended it; the store's exception didn't
        return handled

    with caplog.at_level(logging.DEBUG):
        assert asyncio.run(scenario()) == []
    assert seen == ['swallowed'] and CANARY not in caplog.text


# --- lead's additions: the worker's own cancel vs the store's, and bounded shutdown/flush ----------------

def test_a_cancel_the_store_raises_is_that_items_failure_not_the_workers_end(store, switches, caplog):
    store_failing_once(store, 'cancel')

    async def scenario():
        wire_with(store, switches)
        await queue_one(1)
        await queue_one(2)
        await signals.flush()
        return signals._config.worker.done()

    with caplog.at_level(logging.DEBUG):
        assert asyncio.run(scenario()) is False
    assert len(store.rows) == 1 and 'signal not stored: CancelledError' in caplog.text


@pytest.mark.parametrize('stubborn', [False, True])
def test_shutdown_mid_commit_returns_within_the_bound_with_nothing_leaking(store, switches, caplog, stubborn):
    async def commit(mutation):
        try:
            await asyncio.sleep(3600)
        except asyncio.CancelledError:
            if not stubborn:
                raise
            try:
                await asyncio.sleep(3600)  # ignores the first cancel
            except asyncio.CancelledError:
                raise RuntimeError(CANARY) from None

    store.commit = commit

    async def scenario():
        handled = capture_loop_errors()
        wire_with(store, switches, timeout=30)
        await queue_one(1)
        await asyncio.sleep(0.01)  # in the middle of `commit`
        worker = signals._config.worker
        started = time.monotonic()
        await signals.shutdown(bound=0.4)
        assert time.monotonic() - started < 1
        assert worker.done()
        await asyncio.sleep(0.01)
        return handled

    with caplog.at_level(logging.DEBUG):
        handled = asyncio.run(scenario())
    assert handled == [] and CANARY not in caplog.text


def test_flush_gives_up_after_its_bound_and_logs_the_type_only(store, switches, caplog):
    async def hang(mutation):
        await asyncio.sleep(3600)

    store.commit = hang

    async def scenario():
        wire_with(store, switches, timeout=30)
        await queue_one(1)
        started = time.monotonic()
        await signals.flush(bound=0.05)
        assert time.monotonic() - started < 1
        await signals.shutdown(bound=0.2)

    with caplog.at_level(logging.DEBUG):
        asyncio.run(scenario())
    assert [r.getMessage() for r in caplog.records if 'gave up' in r.getMessage()] == [
        'signal flush gave up: TimeoutError']
