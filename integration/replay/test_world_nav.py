"""The fake Discord's navigation writes (pin, edit, delete, reactions, threads), permissions and ambiguous failures."""

import asyncio
import datetime as dt
import json
import threading
from types import SimpleNamespace
from unittest.mock import AsyncMock

import discord
import pytest

from fri.fri_actions import Actions
from fri.fri_errors import message_gone
from fri.fri_memes import carried
from replay.harness import (
    CONFIGURED,
    FRI,
    GAMING,
    MAX_SLEEPS,
    Delete,
    Edit,
    FailNextWrite,
    Inspect,
    Pin,
    React,
    Replay,
    Scenario,
    SetPermission,
    VirtualClockCap,
    run,
)
from replay.scenarios import ASH, BO, NAVIGATION
from replay.sched import Injector
from replay.transcript import lines

FLAGS = ('view_channel', 'read_message_history', 'send_messages', 'send_messages_in_threads', 'add_reactions',
         'manage_messages', 'pin_messages', 'create_public_threads', 'create_private_threads')
NONE = {flag: False for flag in FLAGS}
VIEW = {**NONE, 'view_channel': True}


def go(tmp_path, body, *steps, injector=None):
    """Run `body(replay)` as an Inspect step and return (replay, its result)."""
    out = {}

    async def inspect(replay):
        out['value'] = await body(replay)
    replay = Replay(Scenario('nav_unit', 'unit', [*steps, Inspect('go', inspect)], edits_stick=True), tmp_path, injector=injector).run()
    return replay, out.get('value')


def msg(replay, user=BO, text='hello there', label=''):
    return replay.world.message(user, text, CONFIGURED, label=label)


def perms(replay, flags):
    replay.world.act(SetPermission(CONFIGURED, FRI, flags))


async def raised(call):
    try:
        await call
    except discord.HTTPException as exc:
        return exc
    return None


async def crossed(replay, kind, call):
    """Run a Fri call; its first event is checkpoint(kind), then its payload reaches the discord sink."""
    before = len(replay.sched.log)
    result = await call
    events = [e for e in replay.sched.log[before:] if e[0] != 'step']
    assert events[:2] == [('checkpoint', kind), ('sink', 'discord')], events
    return result, json.loads(replay.streams['discord'][-1][1])


def test_every_new_method_checkpoints_then_records_its_payload(tmp_path):
    async def body(r):
        own, other = msg(r, FRI, 'own words'), msg(r, BO, 'bo words')
        ch = other.channel
        _, p = await crossed(r, 'discord.pin', other.pin())
        assert p == {'pin': other.id} and other.pinned
        _, p = await crossed(r, 'discord.unpin', other.unpin())
        assert p == {'unpin': other.id} and not other.pinned
        _, p = await crossed(r, 'discord.edit', own.edit(content='own words v2'))
        assert p == {'content': 'own words v2', 'edit': own.id} and own.content == 'own words v2' and own.edited_at
        _, p = await crossed(r, 'discord.reaction', other.add_reaction('🔥'))
        assert p == {'emoji': '🔥', 'react': other.id}
        _, p = await crossed(r, 'discord.unreaction', other.remove_reaction('🔥', r.world.guild.me))
        assert p == {'emoji': '🔥', 'unreact': other.id, 'user': FRI} and not other.reactions
        thread, p = await crossed(r, 'discord.thread', other.create_thread(name='side notes'))
        assert p == {'message': other.id, 'name': 'side notes', 'thread': CONFIGURED}
        assert thread.id == other.id and thread.parent_id == CONFIGURED and r.world.channels[thread.id] is thread
        thread2, p = await crossed(r, 'discord.thread', ch.create_thread(name='loose'))
        assert p == {'message': None, 'name': 'loose', 'thread': CONFIGURED} and thread2.parent_id == CONFIGURED
        _, p = await crossed(r, 'discord.delete', own.delete())
        assert p == {'delete': own.id} and own.id not in r.world.rows
        await other.pin()
        pins = [m.id async for m in ch.pins(limit=5)]
        assert pins == [other.id] and json.loads(r.streams['discord'][-1][1]) == {'limit': 5, 'pins': CONFIGURED}
        await other.add_reaction('👍')
        users = [u.id async for u in other.reactions[0].users()]
        assert users == [FRI] and json.loads(r.streams['discord'][-1][1]) == {'emoji': '👍', 'reactors': other.id}
        # 'discord.fetch' for both reads
        assert r.sched.kinds.count('discord.fetch') >= 2
    go(tmp_path, body)


@pytest.mark.parametrize('kind', ['pin', 'unpin', 'edit', 'react', 'delete', 'thread'])
def test_an_injector_at_the_checkpoint_runs_before_the_effect(kind, tmp_path):
    """The action withdraws the target message; Fri's call then finds it gone and changes nothing."""
    calls = {
        'pin': ('discord.pin', lambda m: m.pin()), 'unpin': ('discord.unpin', lambda m: m.unpin()),
        'edit': ('discord.edit', lambda m: m.edit(content='changed')),
        'react': ('discord.reaction', lambda m: m.add_reaction('🔥')),
        'delete': ('discord.delete', lambda m: m.delete()),
        'thread': ('discord.thread', lambda m: m.create_thread(name='t'))}
    point, call = calls[kind]
    seen = {}

    async def body(r):
        m = msg(r, FRI, 'fri words', label='target')
        seen['id'] = m.id
        seen['error'] = await raised(call(m))
        return m
    count = go(tmp_path/'count', body)[0]
    k = count.sched.kinds.index(point)
    replay, m = go(tmp_path/'run', body, injector=Injector(
        ('checkpoint', k), lambda r: r.world.delete(BO, r.world.labels['target'])))
    assert isinstance(seen['error'], discord.NotFound)
    assert (m.content, m.pinned, m.reactions, m.id in replay.world.threads) == ('fri words', False, [], False)
    assert replay.world.item(m.id) is m and m.id not in replay.world.rows


def test_ambiguous_failure_applies_the_effect_or_not_then_raises(tmp_path):
    async def body(r):
        w = r.world
        m = msg(r, FRI, 'fri words')
        other = msg(r, BO, 'bo words')
        ch = m.channel

        async def attempt(applied, call):
            w.act(FailNextWrite(applied))
            error = await raised(call)
            assert type(error) is discord.HTTPException, error  # ambiguous, not a Forbidden or NotFound
            assert w.ambiguous is None  # one write only
            return await ch.fetch_message(m.id)

        assert (await attempt(True, other.pin())) and other.pinned
        await attempt(True, other.unpin())
        assert not other.pinned
        await attempt(False, other.pin())
        assert not other.pinned
        await other.pin()
        await attempt(False, other.unpin())
        assert other.pinned
        await attempt(False, m.edit(content='x'))
        assert m.content == 'fri words' and m.edited_at is None
        await attempt(True, m.edit(content='x'))
        assert m.content == 'x' and m.edited_at
        await attempt(False, other.add_reaction('🔥'))
        assert not other.reactions
        await attempt(True, other.add_reaction('🔥'))
        assert [(x.emoji, x.me) for x in (await ch.fetch_message(other.id)).reactions] == [('🔥', True)]
        await attempt(False, other.create_thread(name='t'))
        assert other.id not in w.threads and other.id not in w.channels
        await attempt(True, other.create_thread(name='t'))
        assert w.channels[other.id].parent_id == CONFIGURED
        count = len(w.rows)
        await attempt(False, ch.send('hi'))
        assert len(w.rows) == count
        await attempt(True, ch.send('hi'))
        assert len(w.rows) == count+1
        await attempt(False, m.delete())
        assert (await ch.fetch_message(m.id)) is m
        w.act(FailNextWrite(True))
        assert type(await raised(m.delete())) is discord.HTTPException
        assert (await raised(ch.fetch_message(m.id))).__class__ is discord.NotFound
        assert m.id not in [x.id async for x in ch.history(limit=50)]
    go(tmp_path, body)


def test_each_write_without_its_permission_is_forbidden_and_changes_nothing(tmp_path):
    async def body(r):
        w = r.world
        own, other = msg(r, FRI, 'own words'), msg(r, BO, 'bo words')
        ch = other.channel
        thread = await other.create_thread(name='t')
        perms(r, NONE)
        denied = [other.pin(), other.unpin(), other.add_reaction('🔥'), other.remove_reaction('👍', SimpleNamespace(id=ASH)),
                  other.create_thread(name='u'), ch.create_thread(name='u'), ch.send('hi'), thread.send('hi'),
                  other.delete(), other.edit(content='x'), own.pin()]
        for call in denied:
            error = await raised(call)
            assert isinstance(error, discord.Forbidden) and error.status == 403, call
        assert (other.pinned, own.pinned, other.reactions, other.content) == (False, False, [], 'bo words')
        assert other.id in w.rows and w.threads == {other.id: other.id} and len(w.rows) == 2
        perms(r, VIEW)
        assert await raised(own.delete()) is None and own.id not in w.rows  # an author may delete their own message
        perms(r, {**VIEW, 'manage_messages': True})  # manage_messages alone doesn't pin
        assert isinstance(await raised(other.pin()), discord.Forbidden)
        perms(r, {**VIEW, 'pin_messages': True})
        assert await raised(other.pin()) is None and other.pinned
        assert await raised(other.unpin()) is None and not other.pinned
        perms(r, {**VIEW, 'manage_messages': True})  # another's message: delete, never edit
        assert await raised(other.edit(content='x')) is not None  # nobody edits another's message
        assert await raised(other.delete()) is None
        perms(r, {**VIEW, 'add_reactions': True, 'read_message_history': True})
        assert await raised(msg(r).add_reaction('🔥')) is None
        perms(r, {**VIEW, 'send_messages_in_threads': True})
        assert await raised(thread.send('in thread')) is None
        assert isinstance(await raised(ch.send('in channel')), discord.Forbidden)
        perms(r, {**VIEW, 'send_messages': True})
        assert await raised(ch.send('in channel')) is None
        assert isinstance(await raised(thread.send('in thread')), discord.Forbidden)
        perms(r, {**VIEW, 'create_public_threads': True})
        assert (await ch.create_thread(name='ok', type=discord.ChannelType.public_thread)).parent_id == CONFIGURED
        # a thread follows its parent's overrides until it has its own
        assert w.permissions(thread.id, FRI).create_public_threads and not w.permissions(thread.id, FRI).send_messages
    go(tmp_path, body)


def test_a_member_without_the_permission_is_refused_and_the_scenario_goes_on(tmp_path):
    async def body(r):
        w = r.world
        mine, theirs = msg(r, BO, 'bo words', label='mine'), msg(r, ASH, 'ash words', label='theirs')
        steps = [SetPermission(CONFIGURED, BO, VIEW), Pin(BO, 'theirs'), React(BO, 'theirs', '👍'),
                 Edit(BO, 'theirs', 'x'), Delete(BO, 'theirs'), Edit(BO, 'mine', 'bo words v2'), Delete(ASH, 'mine'),
                 SetPermission(CONFIGURED, BO, {'add_reactions': True, 'pin_messages': True, 'read_message_history': True}),
                 React(BO, 'theirs', '👍'), Pin(BO, 'theirs'), React(BO, 'theirs', '👍', remove=True),
                 SetPermission(CONFIGURED, ASH, {'manage_messages': False}), Delete(ASH, 'mine')]
        for step in steps:
            w.act(step)
        assert [(e, s) for e, s, _ in w.refusals] == [('Forbidden', 'Pin'), ('Forbidden', 'React'),
                                                      ('Forbidden', 'Edit'), ('Forbidden', 'Delete'),
                                                      ('Forbidden', 'Delete')]
        assert (mine.content, theirs.pinned, theirs.reactions) == ('bo words v2', True, [])
        assert mine.id not in w.rows  # Ash has the default all-permissions until the last step
        with pytest.raises(ValueError, match='not Discord permission flags'):
            w.act(SetPermission(CONFIGURED, BO, {'pin_message': True}))
        with pytest.raises(ValueError, match='names no message'):
            w.act(Pin(BO, 'nothing'))
        # a member's own action is not Fri's output: no checkpoint and nothing in the discord sink
        assert 'discord.pin' not in r.sched.kinds and r.streams['discord'] == []
    go(tmp_path, body)


def test_reads_show_the_current_state(tmp_path):
    async def body(r):
        w = r.world
        a, b, c = (msg(r, BO, f'item {i}', label=f'm{i}') for i in range(3))
        ch = a.channel
        await a.pin()
        await c.pin()
        await b.pin()
        assert [m.content async for m in ch.pins(limit=2)] == ['item 1', 'item 2']  # newest pinned first
        await a.add_reaction('🔥')
        w.act(React(ASH, 'm0', '🔥'))
        w.act(React(BO, 'm0', '🔥'))
        w.act(Edit(BO, 'm0', 'item 0, edited'))
        fetched = await ch.fetch_message(a.id)
        assert fetched.content == 'item 0, edited' and fetched.edited_at and fetched.pinned
        assert [(x.emoji, x.me, x.count) for x in fetched.reactions] == [('🔥', True, 3)]
        assert [u.id async for u in fetched.reactions[0].users()] == [BO, ASH, FRI]  # by user id, as Discord lists them
        assert [u.id async for u in fetched.reactions[0].users(limit=2)] == [BO, ASH]
        await a.remove_reaction('🔥', ch.guild.me)
        assert [(x.me, x.count) for x in (await ch.fetch_message(a.id)).reactions] == [(False, 2)]
        w.act(Delete(BO, 'm2'))
        assert isinstance(await raised(ch.fetch_message(c.id)), discord.NotFound)
        assert [m.id async for m in ch.pins()] == [b.id, a.id] and c.id not in [m.id async for m in ch.history()]
        # a thread has its own history and its own channel record
        thread = await b.create_thread(name='b notes')
        await thread.send('inside')
        assert [m.content async for m in thread.history()] == ['inside']
        assert 'inside' not in [m.content async for m in ch.history()]
        assert thread.name == 'b notes' and w.channels[thread.id] is thread
    go(tmp_path, body)


def test_limits_and_refusals_match_discord(tmp_path):
    async def body(r):
        items = [msg(r, BO, f'item {i}') for i in range(251)]
        for item in items[:250]:
            await item.pin()
        assert (await raised(items[250].pin())).status == 400  # a full pin list
        await items[0].pin()  # already pinned: fine
        assert (await raised(items[0].create_thread(name=''))).status == 400
        assert (await raised(items[0].create_thread(name='x'*101))).status == 400
        await items[0].create_thread(name='x'*100)
        assert (await raised(items[0].create_thread(name='again'))).status == 400
        assert isinstance(await raised(r.world.channels[CONFIGURED].fetch_message(1)), discord.NotFound)
    go(tmp_path, body)


def test_the_navigation_scenario_passes_and_two_runs_are_byte_identical(tmp_path):
    first, second = [], []
    for out, sub in ((first, 'a'), (second, 'b')):
        run(NAVIGATION, tmp_path/sub, after=lambda r, out=out: out.extend([lines(r, 'abcdef1'), r.ordered()]))
    assert first == second
    report = run(NAVIGATION, tmp_path/'c')
    assert all(c['passed'] for c in report['checks']) and report['controller_errors'] == []
    steps = [json.loads(row) for row in first[0][1:]]
    kinds = {kind for step in steps for kind in step['checkpoints']}
    assert {'discord.pin', 'discord.unpin', 'discord.edit', 'discord.delete', 'discord.reaction',
            'discord.thread'} <= kinds


# ---- Round 1 corrections (E-11 r1) ----

@pytest.mark.parametrize('flags', [{'view_channel': False}, {'read_message_history': False}], ids=['view', 'history'])
def test_r1_reads_are_forbidden_without_access_and_a_pin_read_notices(flags, tmp_path):
    async def body(r):
        target = msg(r, BO, 'pinned words')
        ch = target.channel
        await target.pin()
        await target.add_reaction('🔥')
        thread = await msg(r, BO, 'thread starter').create_thread(name='side')
        shown = {m.id: (m.author.id, m.content, m.edited_at, carried(m)) async for m in ch.pins(limit=10)}
        asked = SimpleNamespace(reads=[{'shown': shown, 'channel': ch, 'pins': 10}], agent=SimpleNamespace(deleted=AsyncMock()),
                                guild=None)
        assert await Actions.reads_unchanged(asked) is True
        reaction = (await ch.fetch_message(target.id)).reactions[0]
        perms(r, {**{flag: True for flag in FLAGS}, **flags})  # access revoked after Fri read the pin
        reads = {'fetch': lambda: ch.fetch_message(target.id), 'history': lambda: _drain(ch.history()),
                 'pins': lambda: _drain(ch.pins()), 'users': lambda: _drain(reaction.users()),
                 'thread history': lambda: _drain(thread.history())}  # a thread reads through its parent's access
        for name, read in reads.items():
            assert isinstance(await raised(read()), discord.Forbidden), name
        assert await Actions.reads_unchanged(asked) is False
    go(tmp_path, body)


async def _drain(iterator):
    return [item async for item in iterator]


def test_r1_a_reaction_read_names_its_message_and_finds_it_gone_at_its_checkpoint(tmp_path):
    seen = {}

    async def body(r):
        target = r.world.message(BO, 'bo words', CONFIGURED, label='target')
        await target.add_reaction('🔥')
        seen['error'] = await raised(_drain(target.reactions[0].users()))
        seen['sink'] = json.loads(r.streams['discord'][-1][1])
        seen['id'] = target.id
    count = go(tmp_path/'count', body)[0]
    assert seen['sink'] == {'emoji': '🔥', 'reactors': seen['id']}
    k = count.sched.kinds.index('discord.fetch')
    go(tmp_path/'run', body, injector=Injector(('checkpoint', k), lambda r: r.world.delete(BO, r.world.labels['target'])))
    assert isinstance(seen['error'], discord.NotFound) and seen['error'].code == 10008


def test_r1_pins_and_reaction_users_honour_their_cursors(tmp_path):
    async def body(r):
        w, ch = r.world, r.world.channels[CONFIGURED]
        first, second, third = (msg(r, BO, f'item {i}') for i in range(3))
        for item in (first, second, third):
            w.clock.advance(10)
            await item.pin()
        cut = dt.datetime.fromtimestamp(w.clock.now-5, dt.timezone.utc)  # between the second and third pins
        marker = discord.Object(id=discord.utils.time_snowflake(cut))
        assert await _ids(ch.pins()) == [third.id, second.id, first.id]
        assert await _ids(ch.pins(before=cut)) == [second.id, first.id]
        assert await _ids(ch.pins(before=marker)) == [second.id, first.id]
        assert await _ids(ch.pins(before=cut, oldest_first=True)) == [first.id, second.id]
        assert await _ids(ch.pins(limit=1)) == [third.id] and await _ids(ch.pins(limit=None)) == [third.id, second.id, first.id]
        for user in (FRI, ASH, BO):
            w.react(user, first.id, '🔥')
        users = (await ch.fetch_message(first.id)).reactions[0].users
        assert await _ids(users()) == [BO, ASH, FRI]
        assert await _ids(users(after=discord.Object(id=ASH))) == [FRI]
        assert await _ids(users(after=discord.Object(id=BO), limit=1)) == [ASH] and await _ids(users(limit=0)) == []
    go(tmp_path, body)


async def _ids(iterator):
    return [getattr(item, 'id') async for item in iterator]


def rule_cases():
    """(id, flags on top of view-only, the call, allowed). The rest of the model is in discord.py 2.7.1's docs."""
    return [
        ('view-first-send', {'view_channel': False, 'send_messages': True}, lambda c: c.ch.send('x'), False),
        ('view-first-thread-send', {'view_channel': False, 'send_messages_in_threads': True}, lambda c: c.thread.send('x'), False),
        ('view-first-react', {'view_channel': False, 'add_reactions': True, 'read_message_history': True},
         lambda c: c.other.add_reaction('🔥'), False),
        ('view-first-pin', {'view_channel': False, 'pin_messages': True}, lambda c: c.other.pin(), False),
        ('view-first-own-delete', {'view_channel': False}, lambda c: c.own.delete(), False),
        ('view-first-own-edit', {'view_channel': False}, lambda c: c.own.edit(content='x'), False),
        ('view-first-thread', {'view_channel': False, 'create_public_threads': True}, lambda c: c.fresh.create_thread(name='t'), False),
        ('send', {'send_messages': True}, lambda c: c.ch.send('x'), True),
        ('send-needs-send', {'send_messages_in_threads': True}, lambda c: c.ch.send('x'), False),
        ('thread-send', {'send_messages_in_threads': True}, lambda c: c.thread.send('x'), True),
        ('thread-send-needs-its-flag', {'send_messages': True}, lambda c: c.thread.send('x'), False),
        ('reply-needs-history', {'send_messages': True}, lambda c: c.other.reply('x'), False),
        ('reply', {'send_messages': True, 'read_message_history': True}, lambda c: c.other.reply('x'), True),
        ('react-needs-history', {'add_reactions': True}, lambda c: c.other.add_reaction('🔥'), False),
        ('react-needs-add', {'read_message_history': True}, lambda c: c.other.add_reaction('🔥'), False),
        ('react', {'add_reactions': True, 'read_message_history': True}, lambda c: c.other.add_reaction('🔥'), True),
        ('pin-needs-pin-messages', {'manage_messages': True}, lambda c: c.other.pin(), False),
        ('pin', {'pin_messages': True}, lambda c: c.other.pin(), True),
        ('unpin-needs-pin-messages', {'manage_messages': True}, lambda c: c.pinned.unpin(), False),
        ('unpin', {'pin_messages': True}, lambda c: c.pinned.unpin(), True),
        ('delete-other-needs-manage', {}, lambda c: c.other.delete(), False),
        ('delete-other', {'manage_messages': True}, lambda c: c.other.delete(), True),
        ('delete-own', {}, lambda c: c.own.delete(), True),
        ('edit-own', {}, lambda c: c.own.edit(content='x'), True),
        ('edit-other-never', {'manage_messages': True}, lambda c: c.other.edit(content='x'), False),
        ('thread-from-message', {'create_public_threads': True}, lambda c: c.fresh.create_thread(name='t'), True),
        ('thread-from-message-needs-public', {'create_private_threads': True}, lambda c: c.fresh.create_thread(name='t'), False),
        ('loose-thread-needs-private', {'create_public_threads': True}, lambda c: c.ch.create_thread(name='t'), False),
        ('loose-thread', {'create_private_threads': True}, lambda c: c.ch.create_thread(name='t'), True),
    ]


@pytest.mark.parametrize('flags,call,allowed', [c[1:] for c in rule_cases()], ids=[c[0] for c in rule_cases()])
def test_r1_one_permission_model(flags, call, allowed, tmp_path):
    async def body(r):
        w = r.world
        ctx = SimpleNamespace(own=msg(r, FRI, 'own words'), other=msg(r, BO, 'bo words'), fresh=msg(r, BO, 'fresh'),
                  pinned=msg(r, BO, 'pinned'))
        ctx.ch = ctx.other.channel
        w.pin(BO, ctx.pinned.id)
        ctx.thread = await ctx.other.create_thread(name='t')
        perms(r, {**VIEW, **flags})
        error = await raised(call(ctx))
        assert (error is None) if allowed else isinstance(error, discord.Forbidden)
    go(tmp_path, body)


def test_r1_a_thread_has_no_permission_overwrites_of_its_own(tmp_path):
    async def body(r):
        thread = await msg(r).create_thread(name='t')
        with pytest.raises(ValueError, match='thread'):
            r.world.act(SetPermission(thread.id, FRI, {'send_messages_in_threads': True}))
        perms(r, {**VIEW, 'send_messages_in_threads': True})
        assert await raised(thread.send('ok')) is None
        perms(r, {'view_channel': False})  # the parent's denial is the thread's
        assert isinstance(await raised(thread.send('no')), discord.Forbidden)
    go(tmp_path, body)


def test_r1_thread_creation_rules_and_labels(tmp_path):
    async def body(r):
        w, ch = r.world, r.world.channels[CONFIGURED]
        elsewhere = w.message(BO, 'in another channel', GAMING)
        assert isinstance(await raised(ch.create_thread(name='t', message=elsewhere)), discord.NotFound)
        starter = msg(r, BO, 'starter')
        thread = await starter.create_thread(name='side')
        assert thread.type is discord.ChannelType.public_thread
        inside = await thread.send('inside')
        error = await raised(inside.create_thread(name='nested'))
        assert error is not None and error.status == 400 and inside.id not in w.threads
        loose = await ch.create_thread(name='loose')  # no message and no type: private, as discord.py 2.7.1 does
        assert loose.type is discord.ChannelType.private_thread
        public = await ch.create_thread(name='open', type=discord.ChannelType.public_thread)
        assert public.type is discord.ChannelType.public_thread
        assert ch.threads == [thread, loose, public]
        await loose.send('hello')
    replay, _ = go(tmp_path, body)
    rows = [json.loads(row) for row in lines(replay, 'abcdef1')]
    assert {out['channel'] for row in rows[1:] for out in row['out']} == {'general/thread1', 'general/thread2'}
    assert {'general/thread1', 'general/thread2', 'general/thread3'} <= set(rows[0]['channels'])


def test_r1_a_reference_finds_a_delivery_that_applied_but_was_marked_failed(tmp_path):
    async def body(r):
        w = r.world
        w.act(FailNextWrite(applied=True))
        assert type(await raised(w.channels[CONFIGURED].send('stored but failed'))) is discord.HTTPException
        (delivery,) = r.steps[-1].deliveries
        assert delivery.failed and delivery.message_id in w.rows
        assert w.resolve('@setup') == delivery.message_id
    go(tmp_path, body)


def test_r1_a_reply_needs_its_target_to_exist_and_be_readable(tmp_path):
    async def body(r):
        w = r.world
        gone, seen = msg(r, BO, 'soon gone'), msg(r, BO, 'seen')
        w.delete(BO, gone.id)
        before = len(w.rows)
        error = await raised(gone.reply('too late'))
        assert isinstance(error, discord.NotFound) and error.code == 10008 and len(w.rows) == before
        assert r.steps[-1].deliveries[-1].failed
        perms(r, {**{flag: True for flag in FLAGS}, 'read_message_history': False})
        assert isinstance(await raised(seen.reply('no access')), discord.Forbidden) and len(w.rows) == before
    go(tmp_path, body)


def test_r1_a_refused_write_leaves_the_armed_failure_for_the_write_that_reaches_the_effect(tmp_path):
    async def body(r):
        w, ch = r.world, r.world.channels[CONFIGURED]
        items = [msg(r, BO, f'item {i}') for i in range(251)]
        for item in items[:250]:
            w.pin(BO, item.id)
        gone, other = msg(r, BO, 'gone'), items[0]
        w.delete(BO, gone.id)
        w.act(FailNextWrite(applied=True))
        refused = [(await raised(items[250].pin())), (await raised(other.create_thread(name=''))),
                   (await raised(gone.pin())), (await raised(gone.edit(content='x')))]
        perms(r, VIEW)
        refused.append(await raised(ch.send('no permission')))
        perms(r, {flag: True for flag in FLAGS})
        assert [type(e) for e in refused] == [discord.HTTPException, discord.HTTPException, discord.NotFound,
                                              discord.Forbidden, discord.Forbidden]
        assert w.ambiguous == 'applied'
        error = await raised(ch.send('reaches the effect'))
        assert type(error) is discord.HTTPException and error.status == 503 and w.ambiguous is None
    go(tmp_path, body)


def test_r1_shapes_match_discord(tmp_path):
    async def body(r):
        w, ch = r.world, r.world.channels[CONFIGURED]
        items = [msg(r, BO, f'item {i}') for i in range(251)]
        for item in items[:250]:
            await item.pin()
        assert (await raised(items[250].pin())).status == 400
        assert len(await _ids(ch.pins(limit=None))) == 250 and len(await _ids(ch.pins())) == 50
        own = msg(r, FRI, 'mine')
        assert await own.edit(content='mine, v2') is own and own.content == 'mine, v2'
        gone = msg(r, BO, 'gone')
        w.delete(BO, gone.id)
        for call in (ch.fetch_message(gone.id), gone.pin(), gone.add_reaction('🔥'), gone.delete()):
            error = await raised(call)
            assert isinstance(error, discord.NotFound) and error.code == 10008 and message_gone(error)
        assert w.channels[CONFIGURED].threads == []
    go(tmp_path, body)


def test_r1_a_parent_cycle_fails_fast_instead_of_looping(tmp_path):
    async def body(r):
        thread = await msg(r).create_thread(name='t')
        r.world.channels[CONFIGURED].parent_id = thread.id  # a thread made its own parent's ancestor
        with pytest.raises(ValueError, match='own ancestor'):
            r.world.permissions(thread.id, FRI)
        with pytest.raises(ValueError, match='own ancestor'):
            await _drain(r.world.channels[CONFIGURED].history())
    go(tmp_path, body)


def test_r1_an_inspect_that_returns_a_task_does_not_wait_for_it(tmp_path):
    async def forever():
        while True:
            await asyncio.sleep(30)
    replay = Replay(Scenario('task_value', '', [Inspect('task', lambda r: asyncio.ensure_future(forever()))]), tmp_path).run()
    assert isinstance(replay.inspections['task'], asyncio.Future)


def test_r1_a_never_ending_poll_awaited_by_the_scenario_crashes_with_the_clock_cap(tmp_path):
    async def poll():
        while True:
            await asyncio.sleep(30)
    with pytest.raises(VirtualClockCap) as caught:
        Replay(Scenario('endless', '', [Inspect('poll', lambda r: poll())]), tmp_path).run()  # a coroutine: awaited
    assert caught.value.reason == 'virtual clock cap' and 'virtual clock cap' in str(caught.value)


def test_r1_a_scenario_may_raise_its_own_clock_cap(tmp_path):
    async def sleeper(replay):
        for _ in range(MAX_SLEEPS+10):
            await asyncio.sleep(1)
    with pytest.raises(VirtualClockCap):
        Replay(Scenario('long', '', [Inspect('sleep', sleeper)]), tmp_path/'default').run()
    longer = Replay(Scenario('long', '', [Inspect('sleep', sleeper)], max_sleeps=MAX_SLEEPS+100), tmp_path/'raised').run()
    assert longer.sleeps >= MAX_SLEEPS+10


# ---- round 2

def test_r2_a_naive_pin_cursor_is_local_time(tmp_path):
    async def body(r):
        m = msg(r, BO)
        await m.pin()
        ch = m.channel
        assert [p.id async for p in ch.pins(before=dt.datetime(2100, 1, 1))] == [m.id]  # naive, as discord.py takes it
        assert [p.id async for p in ch.pins(before=dt.datetime(2000, 1, 1))] == []
        assert [p.id async for p in ch.pins(before=dt.datetime(2100, 1, 1, tzinfo=dt.timezone.utc))] == [m.id]
    go(tmp_path, body)


def test_r2_the_pin_page_is_the_newest_pins_reversed_when_oldest_first(tmp_path):
    async def body(r):
        first, second, third = msg(r, BO, 'a'), msg(r, BO, 'b'), msg(r, BO, 'c')
        for m in (first, second, third):
            await m.pin()
        ch = first.channel
        assert [p.id async for p in ch.pins(limit=2)] == [third.id, second.id]
        assert [p.id async for p in ch.pins(limit=1, oldest_first=True)] == [third.id]
        assert [p.id async for p in ch.pins(limit=2, oldest_first=True)] == [second.id, third.id]
        assert [p.id async for p in ch.pins(oldest_first=True)] == [first.id, second.id, third.id]
    go(tmp_path, body)


def test_r2_a_failed_delivery_waits_for_validation_and_stays_armed_when_it_refuses(tmp_path):
    async def body(r):
        w = r.world
        target, gone = msg(r, BO, 'target'), msg(r, BO, 'gone')
        ch = target.channel
        w.delete(BO, gone.id)
        w.fail_next_delivery = True
        error = await raised(gone.reply('x'))
        assert isinstance(error, discord.NotFound) and error.code == 10008 and w.fail_next_delivery
        perms(r, VIEW)
        error = await raised(ch.send('x'))  # no send_messages
        assert isinstance(error, discord.Forbidden) and w.fail_next_delivery
        perms(r, NONE)
        error = await raised(target.reply('x'))  # no view_channel: hidden
        assert isinstance(error, discord.Forbidden) and w.fail_next_delivery
        perms(r, {**NONE, 'view_channel': True, 'send_messages': True, 'read_message_history': True})
        error = await raised(target.reply('x'))  # now valid: the armed failure fires, once
        assert error.status == 503 and not w.fail_next_delivery
        assert (await ch.send('after')) is not None
    go(tmp_path, body)


def test_r2_an_applied_edit_returns_the_edited_message_even_when_edits_do_not_stick(tmp_path):
    seen = {}

    async def body(replay):
        m = msg(replay, FRI, 'before')
        receipt = await m.edit(content='after')
        seen.update(content=receipt.content, edited=receipt.edited_at, stored=m.content, stored_edited=m.edited_at)
    Replay(Scenario('edit_receipt', '', [Inspect('go', body)]), tmp_path).run()  # edits_stick off, the default
    assert seen['content'] == 'after' and seen['edited'] is not None
    assert (seen['stored'], seen['stored_edited']) == ('before', None)  # what the World keeps is unchanged


def test_r2_a_bounded_poll_that_retries_on_exception_ends_at_the_cap(tmp_path):
    attempts = []

    async def poll(replay):
        for _ in range(1000):
            try:
                attempts.append(1)
                await asyncio.sleep(1)
            except Exception:
                pass
    with pytest.raises(VirtualClockCap) as caught:
        Replay(Scenario('bounded', '', [Inspect('poll', poll)], max_sleeps=50), tmp_path).run()
    assert caught.value.reason == 'virtual clock cap' and len(attempts) == 51  # the first sleep over the cap ended it
    assert not isinstance(caught.value, Exception)


def test_r2_an_unbounded_poll_that_retries_on_exception_ends_at_the_cap_within_seconds(tmp_path):
    stop, done, out = threading.Event(), threading.Event(), {}

    async def poll(replay):
        while not stop.is_set():  # the real stop flag only keeps a failing run from spinning for ever
            try:
                await asyncio.sleep(1)
            except Exception:
                pass

    def work():
        try:
            Replay(Scenario('unbounded', '', [Inspect('poll', poll)], max_sleeps=50), tmp_path).run()
        except BaseException as exc:
            out['error'] = exc
        done.set()
    threading.Thread(target=work, daemon=True).start()
    ended = done.wait(20)
    stop.set()
    done.wait(20)
    assert ended, 'the poll kept the run alive after the cap'
    assert isinstance(out['error'], VirtualClockCap) and out['error'].reason == 'virtual clock cap'


def test_r2_reaction_users_filters_by_reaction_type(tmp_path):
    async def body(r):
        m = msg(r, BO)
        await m.add_reaction('🔥')
        reaction = m.reactions[0]
        assert [u.id async for u in reaction.users(type=discord.ReactionType.burst)] == []
        assert [u.id async for u in reaction.users(type=discord.ReactionType.normal)] == [FRI]
        assert [u.id async for u in reaction.users()] == [FRI]
    go(tmp_path, body)


def test_r3_a_background_cap_interrupts_a_run_waiting_on_an_unset_event(tmp_path):
    timed_out = False

    async def poll():
        for _ in range(51):
            await asyncio.sleep(1)

    async def body(replay):
        nonlocal timed_out
        task = asyncio.create_task(poll())
        try:
            async with asyncio.timeout(2):  # Bound a failing run independently of the virtual clock.
                await asyncio.Event().wait()
        except TimeoutError:
            timed_out = True
            raise
        finally:
            await asyncio.gather(task, return_exceptions=True)

    with pytest.raises(VirtualClockCap) as caught:
        Replay(Scenario('background_cap', '', [Inspect('wait', body)], max_sleeps=50), tmp_path).run()
    assert not timed_out and caught.value.reason == 'virtual clock cap'


def test_r3_the_cap_stays_the_crash_reason_when_a_finally_raises_afterwards(tmp_path):
    async def body(replay):
        try:
            for _ in range(51):
                await asyncio.sleep(1)
        finally:
            raise RuntimeError('cleanup failed')

    with pytest.raises(VirtualClockCap) as caught:
        Replay(Scenario('cap_then_cleanup', '', [Inspect('poll', body)], max_sleeps=50), tmp_path).run()
    assert caught.value.reason == 'virtual clock cap'



def test_fetched_channel_permissions_survive_deletion_but_io_returns_404(tmp_path):
    async def inspect(replay):
        world = replay.world
        world.perms[(CONFIGURED, FRI)] = {'send_messages': False}
        world.denied.add((CONFIGURED, BO))
        channel = await world.fetch_channel(CONFIGURED)
        world.perms[(CONFIGURED, FRI)]['send_messages'] = True
        world.denied.remove((CONFIGURED, BO))
        assert channel.permissions_for(replay.fri.user).send_messages
        world.channels.pop(CONFIGURED)
        assert channel.permissions_for(replay.fri.user).view_channel
        assert not channel.permissions_for(replay.fri.user).send_messages
        assert not channel.permissions_for(SimpleNamespace(id=BO)).view_channel
        assert len(channel.overwrites.values()) == 1
        with pytest.raises(discord.NotFound) as error:
            await channel.fetch_message(123)
        assert error.value.status == 404
    Replay(Scenario('deleted_channel', '', [Inspect('test', inspect)]), tmp_path).run()


def test_edit_of_purged_message_in_deleted_channel_records_attempt_and_refuses(tmp_path):
    async def body(replay):
        world = replay.world
        sent = msg(replay, FRI, 'before')
        world.channels.pop(sent.channel.id)
        world.rows.pop(sent.id)
        before = list(replay.streams['discord'])
        with pytest.raises(discord.NotFound) as error:
            await sent.edit(content='after')
        assert error.value.status == 404
        assert sent.id not in world.rows and sent.id not in world.gone
        assert sent.content == 'before'
        assert len(replay.streams['discord']) == len(before) + 1
        assert json.loads(replay.streams['discord'][-1][1]) == {'edit': sent.id, 'content': 'after'}
    go(tmp_path, body)
