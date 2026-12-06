"""Correction round 3 (Sol r2 on fri #479): canonical IDs, abandoned tasks, the worker, the rate window."""

import asyncio
import logging

import pytest

from fri.improve import signals
from fri.improve.signals import Kind, Labels, Polarity, Scope, Withdrawal, WithdrawalKind, emit
from fri.kernel.evidence import SourceRef
from fri.kernel.ids import UserId

CANARY = 'canary_private_phrase'
USER = UserId('1000000000000000001')
TURN = SourceRef('turn', '1001')
DAY = 86400


def run(coro):
    return asyncio.run(coro)


def put(sources=frozenset({TURN}), subject=USER, **over):
    args = dict(labels=Labels(category='tone'), polarity=Polarity.NEG, scope=Scope.PUBLIC)
    return run(emit(Kind.REPLY_CHECK, subject=subject, sources=frozenset(sources), **{**args, **over}))


def key():
    return signals.class_key(Kind.REPLY_CHECK, Labels(category='tone'))


# --- 1: canonical turn and message IDs ----------------------------------------------------------------

@pytest.mark.parametrize('ref', [
    SourceRef('turn', '01001'), SourceRef('turn', '00'), SourceRef('turn', '007'),
    SourceRef('message', '02000000000000000001'), SourceRef('message', '0'),
])
def test_a_non_canonical_id_is_refused(ledger, ref):
    assert put({ref}) is None and not ledger.rows


def test_a_leading_zero_subject_is_refused(ledger):
    assert put(subject=UserId('0100000000000000001')) is None and not ledger.rows


def test_no_signal_survives_the_withdrawal_of_its_turn(ledger):
    put({SourceRef('turn', '01001')})
    put({TURN})
    signals.on_withdrawal(Withdrawal(WithdrawalKind.WITHDRAW_TURN, frozenset({TURN})))
    assert not ledger.rows


def test_canonical_ids_are_still_stored(ledger):
    assert put({SourceRef('turn', '0')}) in ledger.rows
    assert put({SourceRef('turn', '9' * 19)}) in ledger.rows
    assert put({SourceRef('message', '1' + '0' * 24)}) in ledger.rows


# --- 2: no abandoned task is kept ----------------------------------------------------------------------

def test_a_caller_cancelled_while_commit_fails_leaves_nothing_abandoned(store, switches, caplog):
    holder = {}

    async def commit(mutation):
        asyncio.get_running_loop().call_soon(holder['caller'].cancel)
        raise RuntimeError(CANARY)

    store.commit = commit
    signals.wire(store, collecting=lambda: True, memory_on=switches.memory_on)

    async def scenario():
        holder['caller'] = asyncio.ensure_future(emit(
            Kind.REPLY_CHECK, labels=Labels(), polarity=Polarity.NEG, subject=USER, scope=Scope.PUBLIC,
            sources=frozenset({TURN})))
        with pytest.raises(asyncio.CancelledError):
            await holder['caller']
        await asyncio.sleep(0.05)
        assert not signals._abandoned

    with caplog.at_level(logging.DEBUG):
        run(scenario())
    assert [r.getMessage() for r in caplog.records if 'signal not stored' in r.getMessage()] == [
        'signal not stored: RuntimeError']
    assert CANARY not in caplog.text and 'never retrieved' not in caplog.text


# --- 3: the worker never ends with an ordinary exception ----------------------------------------------

def test_shutdown_never_hands_an_abandoned_failure_to_the_loop(store, switches, caplog):
    async def stubborn(mutation):
        try:
            await asyncio.sleep(3600)
        except asyncio.CancelledError:
            try:
                await asyncio.sleep(3600)  # cleanup, which the shutdown cancel interrupts
            except asyncio.CancelledError:
                raise RuntimeError(CANARY) from None

    store.commit = stubborn
    signals.wire(store, collecting=lambda: True, memory_on=switches.memory_on, timeout=0.02)
    handled = []

    def handler(loop, context):
        handled.append(context)
        loop.default_exception_handler(context)  # so the root logger sees what the loop would log

    async def scenario():
        asyncio.get_running_loop().set_exception_handler(handler)
        assert await emit(Kind.REPLY_CHECK, labels=Labels(), polarity=Polarity.NEG, subject=USER,
                          scope=Scope.PUBLIC, sources=frozenset({TURN})) is None
        for _ in range(3):
            await asyncio.sleep(0)  # the write is now suspended in its cleanup

    with caplog.at_level(logging.DEBUG):
        run(scenario())
    assert handled == []
    assert CANARY not in caplog.text
    assert all(CANARY not in str(r.args) + r.getMessage() + str(r.exc_info) for r in caplog.records)


# --- 4 and 5: the rate window ---------------------------------------------------------------------------

def test_rates_accepts_an_infinite_window(ledger):
    run(ledger.bump_turn(5, Scope.PUBLIC, 'reply'))
    rate = run(signals.rates(key(), since=0, until=float('inf')))
    assert rate.eligible.value == 1
    assert run(signals.rates(key(), since=float('-inf'), until=float('inf'))).eligible.value == 1


def test_an_inverted_window_counts_nothing(ledger):
    run(ledger.bump_turn(5, Scope.PUBLIC, 'reply'))
    assert run(signals.rates(key(), since=5 * DAY + 100, until=5 * DAY + 50)).eligible.value == 0
    assert run(signals.rates(key(), since=9 * DAY, until=2 * DAY)).eligible.value == 0


def test_an_empty_window_counts_nothing(ledger):
    run(ledger.bump_turn(0, Scope.PUBLIC, 'reply'))
    assert run(signals.rates(key(), since=1, until=1)).eligible.value == 0
    assert run(signals.rates(key(), since=0, until=1)).eligible.value == 1  # a non-empty one still counts


def test_the_midnight_case_still_holds(ledger):
    run(ledger.bump_turn(5, Scope.PUBLIC, 'reply'))
    run(ledger.bump_turn(6, Scope.PUBLIC, 'reply'))
    assert run(signals.rates(key(), since=5 * DAY, until=6 * DAY)).eligible.value == 1
    assert run(signals.rates(key(), since=5 * DAY, until=6 * DAY + 1)).eligible.value == 2
    assert run(signals.rates(key(), since=5 * DAY + 1, until=6 * DAY)).eligible.value == 1
