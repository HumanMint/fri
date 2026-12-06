"""Correction round 2 (Sol r1 on fri #479): source refs, subject, reactions, withdrawal, deadline, audience."""

import asyncio
import logging
import time

import pytest

from fri.improve import signals
from fri.improve.signals import Kind, Labels, Polarity, Scope, Withdrawal, WithdrawalKind, emit
from fri.kernel import epochs
from fri.kernel.audience import Audience
from fri.kernel.audience import Kind as AudienceKind
from fri.kernel.evidence import SourceRef
from fri.kernel.ids import UserId

CANARY = 'canary_private_phrase'
USER = UserId('1000000000000000001')
OTHER = UserId('1000000000000000002')
TURN = SourceRef('turn', '1001')
MESSAGE = SourceRef('message', '2000000000000000001')
DAY = 86400


def run(coro):
    return asyncio.run(coro)


def put(sources=frozenset({TURN}), kind=Kind.REPLY_CHECK, subject=USER, scope=Scope.PUBLIC, **over):
    args = dict(labels=Labels(category='tone'), polarity=Polarity.NEG)
    return run(emit(kind, subject=subject, scope=scope, sources=frozenset(sources), **{**args, **over}))


def react(message=MESSAGE, emoji='\U0001F44E'):
    return run(signals.reaction_signal(message, emoji, channel_readable_by_everyone=True, reactor_is_bot=False,
                                       reactor_is_fri=False, reactor_memory_on=True))


class Tagged(str):
    """A str subclass carrying text beside its value."""

    def __new__(cls, value, note=CANARY):
        obj = super().__new__(cls, value)
        obj.note = note
        return obj


class Unhashable(str):
    __hash__ = None


# --- B1: source refs hold IDs only ---------------------------------------------------------------

def test_reject_plain_text_in_source_id(ledger):
    assert put({SourceRef('message', CANARY)}) is None
    assert put({SourceRef('turn', CANARY)}) is None
    assert put({SourceRef('synthetic', CANARY)}, kind=Kind.EVAL_MISS, subject=None, scope=Scope.SYSTEM) is None
    assert not ledger.rows and CANARY not in repr(ledger.__dict__)


@pytest.mark.parametrize('where', ['id', 'kind'])
def test_reject_source_strings_with_attached_text(ledger, where):
    ref = (SourceRef('turn', Tagged('1001')) if where == 'id' else SourceRef(Tagged('turn'), '1001'))
    assert put({ref}) is None
    assert not ledger.rows and not ledger.mutations


@pytest.mark.parametrize('ref', [
    SourceRef('member', '1000000000000000001'), SourceRef('channel', '3000000000000000001'),
    SourceRef('note', '1'), SourceRef('saved_answer', '1'), SourceRef('summary_generation', '1'),
])
def test_only_turn_message_and_synthetic_sources_are_stored(ledger, ref):
    assert put({ref}) is None and not ledger.rows


@pytest.mark.parametrize('ref', [
    SourceRef('turn', 'turn0001'), SourceRef('turn', '1' * 20), SourceRef('turn', ''), SourceRef('turn', '１２'),
    SourceRef('message', '1' * 26), SourceRef('message', '12a'), SourceRef('message', ''),
])
def test_each_source_kind_has_its_own_id_pattern(ledger, ref):
    assert put({ref}) is None and not ledger.rows


def test_synthetic_sources_are_for_eval_misses_only_and_never_mixed(ledger):
    case = SourceRef('synthetic', 'requests/case-1@abc1234')
    assert put({case}, kind=Kind.REPLY_CHECK, subject=None, scope=Scope.SYSTEM) is None
    assert put({case, TURN}, kind=Kind.EVAL_MISS, subject=None, scope=Scope.SYSTEM) is None
    assert put({case, MESSAGE}, kind=Kind.EVAL_MISS, subject=None, scope=Scope.SYSTEM) is None
    assert not ledger.rows
    assert put({case}, kind=Kind.EVAL_MISS, subject=None, scope=Scope.SYSTEM) in ledger.rows
    for bad in ('requests/case@xyz', 'Requests/case@abc1234', 'requests/case', 'requests/case@abc1234 text'):
        assert put({SourceRef('synthetic', bad)}, kind=Kind.EVAL_MISS, subject=None, scope=Scope.SYSTEM) is None
    assert len(ledger.rows) == 1


# --- B2: the subject's own characters --------------------------------------------------------------

def test_typed_subject_is_validated_at_commit_boundary(ledger, caplog):
    class Lying(str):
        def __str__(self):
            return CANARY

    forged = UserId(Lying('1000000000000000009'))  # the kernel constructor builds from str(value)
    assert str(forged) == CANARY or CANARY in forged  # the forged ID does hold the text
    assert put(subject=forged) is None
    assert not ledger.rows and not ledger.mutations
    assert CANARY not in caplog.text and CANARY not in repr(ledger.__dict__)


# --- B3: a reaction's invariants hold at the one write boundary -----------------------------------

def test_reaction_wrapper_rejects_member_ref(ledger):
    reactor = SourceRef('member', '1000000000000000007')
    assert react(reactor) is None
    assert react('not a ref') is None
    assert react(TURN) is None
    assert not ledger.rows and '1000000000000000007' not in repr(ledger.__dict__)


def test_generic_emit_cannot_store_private_reaction_with_reactor_id(ledger):
    reactor = UserId('1000000000000000007')
    mine = dict(labels=Labels(), polarity=Polarity.NEG, sources=frozenset({MESSAGE}))
    assert run(emit(Kind.REACTION, subject=reactor, scope=Scope.PRIVATE, **mine)) is None
    assert run(emit(Kind.REACTION, subject=reactor, scope=Scope.PUBLIC, **mine)) is None  # a subject at all
    assert run(emit(Kind.REACTION, subject=None, scope=Scope.PRIVATE, **mine)) is None
    assert run(emit(Kind.REACTION, subject=None, scope=Scope.SYSTEM, **mine)) is None
    assert run(emit(Kind.REACTION, subject=None, scope=Scope.PUBLIC, **{**mine, 'sources': frozenset({TURN})})) is None
    two = frozenset({MESSAGE, SourceRef('message', '2000000000000000002')})
    assert run(emit(Kind.REACTION, subject=None, scope=Scope.PUBLIC, **{**mine, 'sources': two})) is None
    assert not ledger.rows and '1000000000000000007' not in repr(ledger.__dict__)
    assert run(emit(Kind.REACTION, subject=None, scope=Scope.PUBLIC, **mine)) in ledger.rows


# --- B4: raw-message withdrawal ---------------------------------------------------------------------

def test_raw_message_withdrawal_removes_subjectless_reaction(ledger):
    sid = react()
    other = react(SourceRef('message', '2000000000000000002'))
    removed = signals.on_withdrawal(Withdrawal(WithdrawalKind.WITHDRAW_MESSAGE, frozenset({MESSAGE})))
    assert removed == {MESSAGE} and set(ledger.rows) == {other} and sid not in ledger.rows


def test_a_channel_scope_change_deletes_nothing(ledger):
    # A signal holds labels and IDs only; D-6's curator checks the channel's audience when it reads source text.
    react()
    put()
    channel = frozenset({SourceRef('channel', '3000000000000000001'), MESSAGE, TURN})
    assert signals.on_withdrawal(Withdrawal(WithdrawalKind.CHANNEL_SCOPE_CHANGED, channel)) == frozenset()
    assert len(ledger.rows) == 2


# --- B5: epochs observed before any await ----------------------------------------------------------

def test_withdrawal_while_memory_is_pending_does_not_recreate_signal(store, caplog):
    async def scenario():
        gate = asyncio.Event()

        async def on(user):
            await gate.wait()
            return True

        signals.wire(store, collecting=lambda: True, memory_on=on)
        task = asyncio.create_task(emit(Kind.REPLY_CHECK, labels=Labels(category='tone'), polarity=Polarity.NEG,
                                        subject=USER, scope=Scope.PUBLIC, sources=frozenset({TURN})))
        await asyncio.sleep(0)  # emit is suspended in the memory check
        epochs._source.bump([TURN])
        signals.on_withdrawal(Withdrawal(WithdrawalKind.WITHDRAW_TURN, frozenset({TURN})))
        gate.set()
        return await task

    assert run(scenario()) is None
    assert not store.rows and 'Stale' in caplog.text


def test_the_mutation_carries_the_epochs_observed_at_emit(ledger, source):
    source.bump([TURN])
    put()
    (mutation,) = ledger.mutations
    assert dict(mutation.read_set.pairs) == {TURN: 1}


# --- B6: no withdrawn data in the adapter ----------------------------------------------------------

@pytest.mark.parametrize('kind', [WithdrawalKind.WITHDRAW_TURN, WithdrawalKind.ERASE_MEMBER])
def test_withdrawal_clears_source_from_captured_mutations(ledger, kind):
    gone = SourceRef('turn', '777777777')
    put({gone})
    keep = put({SourceRef('turn', '1002')}, subject=OTHER)
    signals.on_withdrawal(Withdrawal(kind, frozenset({gone}), USER))
    assert set(ledger.rows) == {keep}
    assert '777777777' not in repr(vars(ledger)) and '777777777' not in repr(ledger.mutations)
    assert len(ledger.mutations) == 1


# --- B7: cancellation ------------------------------------------------------------------------------

@pytest.mark.parametrize('entry', ['emit', 'reaction'])
def test_adapter_cancelled_error_never_crosses_signal_api(store, switches, caplog, entry):
    async def cancelled(mutation):
        raise asyncio.CancelledError

    store.commit = cancelled
    signals.wire(store, collecting=lambda: True, memory_on=switches.memory_on)
    assert (put() if entry == 'emit' else react()) is None
    assert 'CancelledError' in caplog.text


def test_a_cancelled_memory_check_is_contained_too(store, caplog):
    async def cancelled(user):
        raise asyncio.CancelledError

    signals.wire(store, collecting=lambda: True, memory_on=cancelled)
    assert put() is None and 'CancelledError' in caplog.text


def test_the_callers_own_cancellation_propagates(store, switches):
    seen = []

    async def hang(mutation):
        try:
            await asyncio.sleep(3600)
        except asyncio.CancelledError:
            seen.append('cancelled')
            raise

    store.commit = hang
    signals.wire(store, collecting=lambda: True, memory_on=switches.memory_on, timeout=30)

    async def scenario():
        task = asyncio.create_task(emit(Kind.REPLY_CHECK, labels=Labels(), polarity=Polarity.NEG, subject=USER,
                                        scope=Scope.PUBLIC, sources=frozenset({TURN})))
        await asyncio.sleep(0.01)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        await asyncio.sleep(0.01)

    run(scenario())
    assert seen == ['cancelled'] and not store.rows  # the write is cancelled with its caller


# --- B8: the deadline bounds the caller ------------------------------------------------------------

def test_emit_deadline_does_not_wait_for_store_cancellation_cleanup(store, switches, caplog):
    async def slow_cleanup(mutation):
        try:
            await asyncio.sleep(3600)
        except asyncio.CancelledError:
            await asyncio.sleep(0.4)
            raise

    store.commit = slow_cleanup
    signals.wire(store, collecting=lambda: True, memory_on=switches.memory_on, timeout=0.02)
    started = time.monotonic()
    assert put() is None
    assert time.monotonic() - started < 0.2
    assert 'TimeoutError' in caplog.text


def test_wire_refuses_a_synchronous_memory_check(store):
    with pytest.raises(TypeError):
        signals.wire(store, collecting=lambda: True, memory_on=lambda user: True)
    assert put() is None  # nothing installed


def test_a_timed_out_write_that_lands_late_stores_nothing_after_withdrawal(store, switches, caplog):
    original = store.commit

    async def late(mutation):
        try:
            await asyncio.sleep(3600)
        except asyncio.CancelledError:
            await asyncio.sleep(0.1)  # cleanup that outlives the deadline, then the write lands
        return await original(mutation)

    store.commit = late
    signals.wire(store, collecting=lambda: True, memory_on=switches.memory_on, timeout=0.02)

    async def scenario():
        result = await emit(Kind.REPLY_CHECK, labels=Labels(), polarity=Polarity.NEG, subject=USER,
                            scope=Scope.PUBLIC, sources=frozenset({TURN}))
        epochs._source.bump([TURN])
        signals.on_withdrawal(Withdrawal(WithdrawalKind.WITHDRAW_TURN, frozenset({TURN})))
        await asyncio.sleep(0.3)  # the abandoned write finishes
        return result

    assert run(scenario()) is None
    assert not store.rows and not store.mutations
    assert 'Stale' in caplog.text


def test_an_abandoned_writes_late_failure_is_logged_by_type_only(store, switches, caplog):
    async def late_failure(mutation):
        try:
            await asyncio.sleep(3600)
        except asyncio.CancelledError:
            await asyncio.sleep(0.05)
        raise RuntimeError(CANARY)

    store.commit = late_failure
    signals.wire(store, collecting=lambda: True, memory_on=switches.memory_on, timeout=0.02)

    async def scenario():
        await emit(Kind.REPLY_CHECK, labels=Labels(), polarity=Polarity.NEG, subject=USER, scope=Scope.PUBLIC,
                   sources=frozenset({TURN}))
        assert signals._abandoned  # a reference is kept until the task finishes
        await asyncio.sleep(0.2)
        assert not signals._abandoned

    with caplog.at_level(logging.DEBUG):
        run(scenario())
    assert 'RuntimeError' in caplog.text and CANARY not in caplog.text
    assert 'never retrieved' not in caplog.text


# --- B9: reaction_signal never raises --------------------------------------------------------------

def test_reaction_drops_unhashable_source_ref(ledger):
    assert react(SourceRef('message', Unhashable('2000000000000000001'))) is None
    assert not ledger.rows


def test_reaction_with_a_non_string_emoji_or_flag_never_raises(ledger):
    assert run(signals.reaction_signal(MESSAGE, Unhashable('x'), channel_readable_by_everyone=True,
                                       reactor_is_bot=False, reactor_is_fri=False, reactor_memory_on=True)) is None
    assert run(signals.reaction_signal(MESSAGE, None, channel_readable_by_everyone=True,
                                       reactor_is_bot=False, reactor_is_fri=False, reactor_memory_on=True)) is None


# --- D-037: a rate's audience is never wider than the signals it counts ---------------------------

def key(kind=Kind.REPLY_CHECK):
    return signals.class_key(kind, Labels(category='tone'))


def window():
    return dict(since=0, until=time.time() + 60)


def test_private_subject_rate_is_not_server_evidence(ledger):
    put({SourceRef('turn', '1001')}, scope=Scope.PRIVATE)
    rate = run(signals.rates(key(), **window()))
    own = Audience(AudienceKind.OWN, member=USER)
    assert rate.count.value == 1
    assert {rate.count.audience, rate.eligible.audience, rate.members.audience} == {own}


def test_owner_scope_rate_takes_the_owner_audience(ledger):
    put({SourceRef('turn', '1001')}, scope=Scope.OWNER)
    rate = run(signals.rates(key(), **window()))
    assert rate.count.audience == Audience(AudienceKind.OWNER, member=USER)


def test_public_and_system_rates_are_server_readable(ledger):
    put({SourceRef('turn', '1001')})
    put({SourceRef('turn', '1002')}, subject=None, scope=Scope.SYSTEM)
    assert run(signals.rates(key(), **window())).count.audience == Audience(AudienceKind.SERVER)


@pytest.mark.parametrize('second', [
    dict(scope=Scope.PUBLIC),                     # a private signal beside a public one
    dict(scope=Scope.PRIVATE, subject=OTHER),     # two members' private signals
    dict(scope=Scope.OWNER),                      # two scopes of one member
])
def test_a_mixed_rate_that_includes_a_private_signal_is_refused(ledger, second):
    put({SourceRef('turn', '1001')}, scope=Scope.PRIVATE)
    put({SourceRef('turn', '1002')}, **{'subject': USER, **second})
    with pytest.raises(ValueError):
        run(signals.rates(key(), **window()))
    assert run(signals.rates(key(), **window(), scope=Scope.PRIVATE, subject=USER)).count.value == 1  # filtered: fine


# --- the eligible window is half-open --------------------------------------------------------------

def test_eligible_excludes_until_day_at_midnight(ledger):
    run(ledger.bump_turn(5, Scope.PUBLIC, 'reply'))
    run(ledger.bump_turn(6, Scope.PUBLIC, 'reply'))
    put({SourceRef('turn', '1001')})
    k = key()
    assert run(signals.rates(k, since=5 * DAY, until=6 * DAY)).eligible.value == 1  # day 6 starts at `until`
    assert run(signals.rates(k, since=5 * DAY, until=6 * DAY + 1)).eligible.value == 2
    assert run(signals.rates(k, since=5 * DAY + 1, until=6 * DAY)).eligible.value == 1  # a partial first day counts
