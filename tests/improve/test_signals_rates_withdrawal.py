import asyncio
import inspect
import logging
import time

import pytest

from fri.improve import signals
from fri.improve.signals import Kind, Labels, Polarity, Scope, Withdrawal, WithdrawalKind, emit
from fri.kernel.evidence import SourceRef
from fri.kernel.ids import UserId

U1, U2, U3 = (UserId(f'100000000000000000{i}') for i in (1, 2, 3))


def run(coro):
    return asyncio.run(coro)


def put(sources, subject=U1, kind=Kind.REPLY_CHECK, labels=None, scope=Scope.PUBLIC):
    return run(emit(kind, labels=labels or Labels(category='tone'), polarity=Polarity.NEG, subject=subject,
                    scope=scope, sources=frozenset(sources)))


def window():
    return dict(since=0, until=time.time() + 60)


def react(message, emoji='\U0001F44E', **over):
    args = dict(channel_readable_by_everyone=True, reactor_is_bot=False, reactor_is_fri=False,
                reactor_memory_on=True)
    return run(signals.reaction_signal(message, emoji, **{**args, **over}))


def test_rates_count_eligible_turns_and_distinct_members(ledger):
    for n, user in enumerate((U1, U1, U2, None)):
        put({SourceRef('turn', f'600{n}')}, subject=user)
    put({SourceRef('turn', '699')}, labels=Labels(category='vague'))
    for _ in range(7):
        run(ledger.bump_turn(int(time.time() // 86400), Scope.PUBLIC, 'reply'))
    key = signals.class_key(Kind.REPLY_CHECK, Labels(category='tone'))
    rate = run(signals.rates(key, **window()))
    assert (rate.count.value, rate.eligible.value, rate.members.value) == (4, 7, 2)
    assert {s.id for s in rate.count.sources} == {f'600{n}' for n in range(4)}  # the counted signals' sources
    assert run(signals.rates(key, **window(), subject=U2)).count.value == 1
    assert run(signals.rates(key, **window(), scope=Scope.PRIVATE)).count.value == 0
    assert run(signals.rates(key, since=0, until=1)).count.value == 0


def test_three_reactors_on_three_messages_give_no_members(ledger):
    for n in range(3):
        react(SourceRef('message', f'200000000000000010{n}'))
    key = signals.class_key(Kind.REACTION, Labels(), Polarity.NEG)
    rate = run(signals.rates(key, **window()))
    assert rate.count.value == 3 and rate.members.value == 0


def test_rates_refuse_untyped_filters(ledger):
    with pytest.raises(TypeError):
        run(signals.rates('x', **window(), scope='public'))
    with pytest.raises(TypeError):
        run(signals.rates('x', **window(), subject='1'))


def test_signals_older_than_thirty_days_are_pruned(ledger):
    put({SourceRef('turn', '701')})
    ledger.prune(time.time() + 29 * 86400)
    assert len(ledger.rows) == 1
    ledger.prune(time.time() + 31 * 86400)
    assert not ledger.rows


# one source kind per withdrawal kind; the hook matches whatever refs the withdrawal derives
# (signal sources are only turn or message refs; the withdrawal derives whichever of them it covers)
REF_KINDS = {WithdrawalKind.WITHDRAW_TURN: 'turn', WithdrawalKind.WITHDRAW_SAVED: 'turn',
             WithdrawalKind.WITHDRAW_CHANNEL: 'message', WithdrawalKind.REMOVE_NOTE: 'turn',
             WithdrawalKind.CLEAR_SUMMARY: 'turn', WithdrawalKind.NARROW_CONSENT: 'message',
             WithdrawalKind.CLEAR_MEMBER_GROWTH: 'turn', WithdrawalKind.WITHDRAW_MESSAGE: 'message'}


@pytest.mark.parametrize('kind', list(REF_KINDS))
def test_a_withdrawal_removes_the_signals_derived_from_its_sources(ledger, kind):
    canary = '777777777'
    gone = SourceRef(REF_KINDS[kind], canary)
    kept = SourceRef(REF_KINDS[kind], '805')
    shared = SourceRef('turn', '804') if gone.kind == 'message' else SourceRef('message', '2000000000000000804')
    put({gone})
    put({gone, shared}, labels=Labels(category='vague'))  # derived from two sources: removed whole
    keep = put({kept}, subject=U2)
    removed = signals.on_withdrawal(Withdrawal(kind, frozenset({gone}), U1))
    assert removed == {gone}
    assert set(ledger.rows) == {keep}
    assert canary not in repr(ledger.rows)


@pytest.mark.parametrize('kind', [WithdrawalKind.ERASE_MEMBER, WithdrawalKind.MEMORY_OFF])
def test_an_erasure_removes_every_signal_of_the_subject(ledger, kind):
    mine = [SourceRef('turn', f'800{n}') for n in range(3)]
    for ref in mine:
        put({ref})
    keep = put({SourceRef('turn', '801')}, subject=U2)
    fri_wide = put({SourceRef('turn', '802')}, subject=None, scope=Scope.SYSTEM)
    removed = signals.on_withdrawal(Withdrawal(kind, frozenset(), U1))
    assert removed == set(mine)
    assert set(ledger.rows) == {keep, fri_wide}
    with pytest.raises(ValueError):
        Withdrawal(kind, frozenset())  # an erasure names its member


def test_a_pause_deletes_nothing(ledger):
    put({SourceRef('turn', '803')})
    assert signals.on_withdrawal(Withdrawal(WithdrawalKind.PAUSE)) == frozenset()
    assert len(ledger.rows) == 1


def test_every_withdrawal_kind_is_covered():
    assert set(REF_KINDS) | {WithdrawalKind.ERASE_MEMBER, WithdrawalKind.MEMORY_OFF, WithdrawalKind.PAUSE,
                             WithdrawalKind.CHANNEL_SCOPE_CHANGED} == set(WithdrawalKind)


def test_a_withdrawn_reaction_goes_with_its_message(ledger):
    message = SourceRef('message', '2000000000000000201')
    react(message)
    assert signals.on_withdrawal(Withdrawal(WithdrawalKind.WITHDRAW_MESSAGE, frozenset({message}))) == {message}
    assert not ledger.rows


@pytest.mark.parametrize('over', [
    dict(channel_readable_by_everyone=False),  # a DM, the /fri panel or a restricted channel
    dict(reactor_memory_on=False), dict(reactor_is_bot=True), dict(reactor_is_fri=True),
])
def test_a_reaction_that_does_not_qualify_stores_nothing(ledger, over):
    assert react(SourceRef('message', '2000000000000000301'), **over) is None
    assert not ledger.rows and not ledger.mutations and not ledger.turns


def test_an_unmapped_emoji_stores_nothing(ledger):
    assert react(SourceRef('message', '2000000000000000302'), emoji='\U0001F9C0') is None
    assert not ledger.rows


def test_no_reactor_id_reaches_a_row_a_log_or_a_counter(ledger, switches, caplog):
    caplog.set_level(logging.DEBUG)
    canary_user = '999888777666555444'
    asked = []
    async def memory_on(user):
        asked.append(user)
        return True

    switches.memory_on = memory_on
    signals.wire(ledger, collecting=lambda: True, memory_on=switches.memory_on)
    assert react(SourceRef('message', '2000000000000000303')) is not None
    ledger.turns[(0, Scope.PUBLIC, 'reply')] = 1
    row = next(iter(ledger.rows.values()))
    assert row.subject is None and row.scope is Scope.PUBLIC and len(row.sources) == 1
    assert asked == []  # memory is checked at intake, so the ledger asks nothing about the reactor
    for sink in (repr(ledger.rows), repr(ledger.mutations), repr(ledger.turns), caplog.text):
        assert canary_user not in sink
    assert 'user' not in ' '.join(inspect.signature(signals.reaction_signal).parameters)


def test_the_closed_lists_match_the_state_copy_and_the_tool_outcomes():
    from fri.fri_outcomes import Outcome
    from fri.improve import labels
    from fri.state import fri_reply_checks as state

    assert labels.CATEGORIES[:len(state.CATEGORIES)] == state.CATEGORIES
    assert labels.CATEGORIES[len(state.CATEGORIES):] == ('correction', 'reask', 'ignored')
    assert (labels.SEVERITIES, labels.TOPICS, labels.FIXES) == (state.SEVERITIES, state.TOPICS, state.FIXES)
    assert labels.OUTCOMES == tuple(o.value for o in Outcome)


def test_improve_imports_no_state_discord_or_provider_client():
    import ast
    from pathlib import Path

    import fri

    banned = ('fri.state', 'discord', 'anthropic', 'openai', 'httpx', 'aiohttp', 'gene', 'redbot', 'sqlite3')
    for path in (Path(fri.__file__).parent / 'improve').glob('*.py'):
        for node in ast.walk(ast.parse(path.read_text())):
            names = ([a.name for a in node.names] if isinstance(node, ast.Import)
                     else [node.module or ''] if isinstance(node, ast.ImportFrom) and not node.level else [])
            for name in names:
                assert not name.startswith(banned), (path.name, name)
