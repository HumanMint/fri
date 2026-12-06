import asyncio
import logging
import time
from collections.abc import Mapping
from enum import Enum

import pytest

from fri.improve import signals
from fri.improve.signals import Kind, Labels, Polarity, Scope, emit
from fri.kernel.evidence import Readable, SourceRef
from fri.kernel.ids import UserId
from fri.kernel.keys import KEY_NAMES

CANARY = 'canary says the plan is 424242424242424242'
USER = UserId('1000000000000000001')
TURN = SourceRef('turn', '1001')


def run(coro):
    async def settled():  # the signal is queued by `emit`; the worker stores it before the loop closes
        result = await coro
        await signals.flush()
        return result

    return asyncio.run(settled())


def good(**over):
    args = dict(labels=Labels(category='tone'), polarity=Polarity.NEG, subject=USER, scope=Scope.PUBLIC,
                sources=frozenset({TURN}))
    return signals.Kind.REPLY_CHECK, {**args, **over}


def send(**over):
    kind, args = good(**over)
    return run(emit(kind, **args))


def bypass(**fields):
    """A Labels built around its own validation."""
    labels = object.__new__(Labels)
    for name in ('category', 'topic', 'fix', 'severity', 'outcome', 'tool'):
        object.__setattr__(labels, name, fields.get(name))
    return labels


def test_a_canary_in_any_field_is_refused_and_never_stored(ledger, caplog):
    caplog.set_level(logging.DEBUG)
    offered = [
        ('kind', dict(kind=CANARY)),
        ('labels', dict(labels=CANARY)),
        ('category', dict(labels=bypass(category=CANARY))),
        ('topic', dict(labels=bypass(topic=CANARY))),
        ('fix', dict(labels=bypass(fix=CANARY))),
        ('severity', dict(labels=bypass(severity=CANARY))),
        ('outcome', dict(labels=bypass(outcome=CANARY))),
        ('tool', dict(labels=bypass(tool=CANARY))),
        ('unregistered tool', dict(labels=Labels(tool='ghost_tool'))),
        ('polarity', dict(polarity=CANARY)),
        ('subject', dict(subject=CANARY)),
        ('scope', dict(scope=CANARY)),
        ('sources str', dict(sources=frozenset({CANARY}))),
        ('sources text id', dict(sources=frozenset({SourceRef('turn', CANARY)}))),
        ('sources list', dict(sources=[TURN])),
        ('no sources', dict(sources=frozenset())),
        ('private without subject', dict(scope=Scope.PRIVATE, subject=None)),
    ]
    for name, over in offered:
        kind, args = good()
        kind = over.pop('kind', kind)
        assert run(emit(kind, **{**args, **over})) is None, name
    assert not ledger.rows and not ledger.mutations and not ledger.turns
    assert CANARY not in caplog.text and CANARY not in repr(ledger.__dict__)
    for field in ('category', 'topic', 'fix', 'severity', 'outcome'):
        with pytest.raises(ValueError):
            Labels(**{field: CANARY})
    with pytest.raises(ValueError):
        Labels(tool=CANARY)


def test_a_closed_value_is_stored_once(ledger):
    sid = send(labels=Labels(category='correction', topic=None, tool='read_history', outcome='failed'))
    assert sid in ledger.rows
    assert dict(ledger.rows[sid].labels) == {'category': 'correction', 'outcome': 'failed', 'tool': 'read_history'}


def test_the_same_kind_and_sources_store_one_signal(ledger):
    first, second = send(), send(sources=frozenset({TURN}))
    assert first == second and len(ledger.rows) == 1
    other = send(sources=frozenset({SourceRef('turn', '1002')}))
    assert other != first and len(ledger.rows) == 2
    assert run(emit(Kind.CORRECTION, labels=Labels(), polarity=Polarity.NEG, subject=USER,
                    scope=Scope.PUBLIC, sources=frozenset({TURN}))) not in (first, other)
    assert len(ledger.rows) == 3


def test_a_reaction_is_idempotent_per_message_and_class(ledger):
    message = SourceRef('message', '2000000000000000001')
    positive = [run(signals.reaction_signal(message, '\U0001F44D', channel_readable_by_everyone=True,
                                            reactor_is_bot=False, reactor_is_fri=False,
                                            reactor_memory_on=True)) for _ in range(3)]
    assert len(set(positive)) == 1 and len(ledger.rows) == 1
    run(signals.reaction_signal(message, '\U0001F44E', channel_readable_by_everyone=True,
                                reactor_is_bot=False, reactor_is_fri=False, reactor_memory_on=True))
    assert len(ledger.rows) == 2  # the other class on the same message is its own signal


def test_known_limit_two_tool_failures_in_one_turn_store_one_signal(ledger):
    # Stated limit: idempotent per (kind, sorted sources), and a tool call's source is its turn, so the
    # second tool's labels are lost. Whether tool calls get their own source kind is decided at M2.
    for tool in ('read_history', 'web_search'):
        run(emit(Kind.TOOL_FAILED, labels=Labels(tool=tool, outcome='failed'), polarity=Polarity.NEG,
                 subject=None, scope=Scope.SYSTEM, sources=frozenset({TURN})))
    (row,) = ledger.rows.values()
    assert dict(row.labels)['tool'] == 'read_history'


def walk(value, path=()):
    if isinstance(value, Mapping):
        for key, item in value.items():
            assert type(key) is str and key in KEY_NAMES, key
            yield from walk(item, path + (key,))
    elif isinstance(value, (tuple, frozenset)):
        for item in value:
            yield from walk(item, path)
    else:
        yield path, value


def test_every_stored_mutation_holds_only_typed_leaves_and_listed_keys(ledger):
    send()
    send(labels=Labels(tool='web_search', outcome='uncertain'), scope=Scope.PRIVATE,
         sources=frozenset({SourceRef('turn', '1004')}))
    run(emit(Kind.EVAL_MISS, labels=Labels(), polarity=Polarity.NEG, subject=None, scope=Scope.SYSTEM,
             sources=frozenset({SourceRef('synthetic', 'requests/case1@abc1234')})))
    run(signals.reaction_signal(SourceRef('message', '2000000000000000002'), '\U0001F621',
                                channel_readable_by_everyone=True, reactor_is_bot=False,
                                reactor_is_fri=False, reactor_memory_on=True))
    assert len(ledger.mutations) == 4
    for mutation in ledger.mutations:
        assert mutation.kind == 'signal'
        for path, leaf in walk(mutation.payload):
            assert not isinstance(leaf, Readable), path
            if path == ('at',):
                assert type(leaf) is float
            else:
                assert isinstance(leaf, (Enum, UserId)) or leaf is None, (path, type(leaf))
        assert mutation.read_set.refs  # the sources travel as the read set
        assert set(mutation.payload) <= KEY_NAMES


def test_a_raising_store_is_logged_by_type_and_never_raised(ledger, caplog):
    async def boom(mutation):
        raise RuntimeError(CANARY)

    ledger.commit = boom
    assert send() is not None  # accepted for writing; the worker's store call then fails
    assert 'RuntimeError' in caplog.text and CANARY not in caplog.text and not ledger.rows


def test_a_hanging_store_costs_one_item_inside_the_bound(store, switches, caplog):
    async def hang(mutation):
        await asyncio.sleep(3600)

    store.commit = hang
    signals.wire(store, collecting=lambda: True, memory_on=switches.memory_on, timeout=0.05)
    started = time.monotonic()
    assert send() is not None
    assert time.monotonic() - started < 0.5
    assert 'TimeoutError' in caplog.text and not store.rows


def test_a_raising_memory_check_costs_nothing(ledger, switches, caplog):
    async def broken(user):
        raise ValueError(CANARY)

    signals.wire(ledger, collecting=lambda: True, memory_on=broken)
    assert send() is not None and not ledger.rows
    assert 'ValueError' in caplog.text and CANARY not in caplog.text


def test_collection_is_off_by_default_and_by_switch(store, switches):
    assert send() is None  # nothing installed
    signals.wire(store, collecting=lambda: switches.collecting, memory_on=switches.memory_on)
    switches.collecting = False
    assert send() is None and not store.rows
    switches.collecting = True
    assert send() in store.rows


def test_a_member_scoped_signal_needs_the_subjects_memory(ledger, switches):
    switches.memory = False
    assert send() is not None and not ledger.rows  # accepted; the worker drops it when memory is off
    assert send(subject=None, scope=Scope.SYSTEM) in ledger.rows  # Fri-wide: no subject, no memory check


def test_an_async_memory_check_works(store):
    async def on(user):
        return user == USER

    signals.wire(store, collecting=lambda: True, memory_on=on)
    assert send() in store.rows
    send(subject=UserId('1000000000000000002'), sources=frozenset({SourceRef('turn', '1003')}))
    assert len(store.rows) == 1
