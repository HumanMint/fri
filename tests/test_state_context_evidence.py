"""`state.chat.context_evidence` (A-3b slice 1, D-016/D-017): parity with the route, the kernel's fenced read, the
per-part sources and the audiences. Synthetic data, C's ids (tests/state_world.py)."""

import asyncio
import itertools
import json
import logging
import sqlite3
import threading
import time
from types import MappingProxyType

import pytest
from state_world import (
    CHANNEL,
    CONVERSATION,
    FRI,
    FRIEND,
    GUILD,
    OTHER_CHANNEL,
    USER,
    body,
    make,
    raw,
    seed,
    src,
)

from fri.kernel import epochs
from fri.kernel.audience import Audience
from fri.kernel.epochs import Stale
from fri.kernel.evidence import ReadSet, SourceRef
from fri.kernel.ids import ChannelId, ConversationId, UserId
from fri.state.context_evidence import PLAIN, _note_audience, _origin
from fri.state.errors import ContextRefused, ContextUnavailable
from fri.state.facade import Chat, State

PUBLIC = Audience.channel(ConversationId(CONVERSATION), everyone_can_read=True)
FLAGS = [dict(zip(('profiles', 'summaries', 'sources', 'dependencies'), on)) for on in itertools.product((False, True), repeat=4)]
ALL = FLAGS[-1]


@pytest.fixture(autouse=True)
def loop_epochs(monkeypatch):
    """Fresh epochs owned by the test's thread."""
    source = epochs.MemoryEpochs()
    monkeypatch.setattr(epochs, '_source', source)
    monkeypatch.setattr(epochs, '_thread', threading.get_ident())
    return source


@pytest.fixture(scope='module')
def world(tmp_path_factory):
    controller, client, store = make(tmp_path_factory.mktemp('ctx'))
    seed(store, client)
    return controller, client, store


def everyone(channel):
    """E-4a's `audience_of` as a fake: every channel is readable by everyone."""
    return Audience.channel(ConversationId(f'public:{channel}'), everyone_can_read=True)


def read(world, audience=PUBLIC, audience_of=everyone, **flags):
    controller, _, _ = world
    return asyncio.run(State(controller).chat.context_evidence(body(**flags), audience, audience_of))


def thaw(value):
    if isinstance(value, (dict, MappingProxyType)):
        return {k: thaw(v) for k, v in value.items()}
    return [thaw(v) for v in value] if isinstance(value, (tuple, list)) else value


def rebuild(ev):
    """What B-6 does: the route's dict back from the parts."""
    out = {}
    for key in ev.keys:
        field = getattr(ev, key)
        if key in ('turns', 'elsewhere', 'profile_origins', 'note_sources'):
            out[key] = [thaw(r.value) for r in field]
        elif key == 'personal_memory':
            out[key] = {**thaw(field.value), 'notes': [thaw(r.value) for r in ev.personal_memory_notes]}
        else:
            out[key] = field if key in PLAIN else thaw(field.value)
    return out


def readables(ev):
    out = []
    for field in ('pending', 'turns', 'facts', 'revision', 'elsewhere', 'requests', 'loops', 'web_research', 'personal_memory',
                  'personal_memory_notes', 'profile_origins', 'note_sources', 'member_summary'):
        value = getattr(ev, field)
        out += list(value) if isinstance(value, tuple) else [value] if value is not None else []
    return out


# --- acceptance 3 and 4: completeness, bytes, a read that prunes ---------------------------------------------------

@pytest.mark.parametrize('flags', FLAGS, ids=lambda f: ''.join(k[0] for k, v in f.items() if v) or 'none')
def test_the_parts_rebuild_the_routes_bytes(world, flags):
    ev = read(world, **flags)
    route = raw(world[1], **flags)
    assert route.status_code == 200
    assert list(ev.keys) == list(route.json())  # the response's keys, in its order
    assert json.dumps(rebuild(ev)) == json.dumps(route.json())
    for key in ev.keys:  # a field whose key is in `keys` is never None
        assert getattr(ev, key) is not None, key


def test_a_private_conversation_rebuilds_too(tmp_path):
    world = make(tmp_path)
    seed(world[2], world[1], 'private:900')
    audience = Audience.dm(UserId(USER), ConversationId('private:900'))
    ev = read(world, audience, conversation_id='private:900', **ALL)
    assert json.dumps(rebuild(ev)) == json.dumps(raw(world[1], conversation_id='private:900', **ALL).json())
    assert ev.loops.value['reminders'] == ()  # a DM's own kind, present though empty


def test_the_mention_branch_returns_its_subset_and_rebuilds(tmp_path):
    controller, client, store = make(tmp_path)
    controller.app.state.agent.update({'enabled': True}, 0, '9')
    event = src(5)
    admitted = client.post('/chat/mentions/admit', headers={'Authorization': 'Bearer ' + FRI}, json={
        'guild_id': GUILD, 'user_id': USER, 'channel_id': CHANNEL, 'conversation_id': CONVERSATION, 'source': event,
        'content': '<@99> hi', 'bot_id': '99'}).json()
    scope = {'source': event, 'mention_grant': admitted['mention_grant']}
    ev = read((controller, client, store), **scope)
    route = raw(client, **scope).json()
    assert list(ev.keys) == list(route) and 'elsewhere' not in ev.keys and 'loops' not in ev.keys
    assert ev.elsewhere is None and ev.turns == () and ev.facts.value == () and ev.pending.value is None
    assert json.dumps(rebuild(ev)) == json.dumps(route)


def test_a_read_that_prunes_matches_the_route(tmp_path):
    controller, client, store = make(tmp_path)
    seed(store, client)
    old = time.time() - 8 * 86400
    with store.connection() as db:
        db.execute('UPDATE chat_turns SET at=? WHERE input=?', (old, 'i love chess'))  # past 7 days
        db.execute('UPDATE web_research SET created=?', (time.time() - 2 * 86400,))  # past 24 hours
        assert (db.execute('SELECT count(*) FROM chat_turns WHERE at<?', (time.time() - 7 * 86400,)).fetchone()[0],
                db.execute('SELECT count(*) FROM web_research').fetchone()[0]) == (1, 1)
    ev = read((controller, client, store), **ALL)
    with store.connection() as db:
        assert (db.execute('SELECT count(*) FROM chat_turns WHERE at<?', (time.time() - 7 * 86400,)).fetchone()[0],
                db.execute('SELECT count(*) FROM web_research').fetchone()[0]) == (0, 0)
    assert 'i love chess' not in [r.value['input'] for r in ev.turns] and ev.web_research.value == ()
    assert json.dumps(rebuild(ev)) == json.dumps(raw(client, **ALL).json())


# --- acceptance 5: audiences ---------------------------------------------------------------------------------------

def test_audiences_are_the_selections_except_where_the_part_says_otherwise(world):
    ev = read(world, **ALL)
    assert ev.facts.audience == Audience.server()
    assert ev.elsewhere and all(r.audience == everyone(OTHER_CHANNEL) for r in ev.elsewhere)
    notes = dict(zip((n.value['evidence'] for n in ev.personal_memory_notes), ev.personal_memory_notes))
    assert notes['i love chess'].audience == PUBLIC  # said here: this conversation's
    assert notes['i like jazz'].audience == Audience.channel(ConversationId(CONVERSATION), everyone_can_read=True)
    for r in readables(ev):
        assert r.audience in (PUBLIC, Audience.server(), everyone(OTHER_CHANNEL), notes['i like jazz'].audience), r
        assert r.sources <= r.read_set.refs


def test_a_dm_read_is_refused_for_a_public_channel(tmp_path):
    world = make(tmp_path)
    seed(world[2], world[1], 'private:900')
    dm = Audience.dm(UserId(USER), ConversationId('private:900'))
    ev = read(world, dm, conversation_id='private:900', **ALL)
    for r in readables(ev):
        if r.audience == dm:
            assert not r.audience.allows(PUBLIC)
        assert r.audience in (dm, Audience.server(), everyone(OTHER_CHANNEL), everyone(CHANNEL), Audience.shared(UserId(USER)), Audience.own(UserId(USER))), r


def test_a_note_moved_in_by_share_stays_shared_and_an_unknown_origin_stays_own():
    me = UserId(USER)
    note = {'scope': 'server'}
    audience = lambda origin, note=note, user=me: _note_audience(note, _origin(origin), user, PUBLIC, everyone)  # noqa: E731
    assert audience('private:9') == Audience.shared(me)  # Share: not asked of Discord
    assert audience(None) == Audience.own(me)
    assert audience('public:x') == Audience.own(me)
    assert _note_audience({'scope': 'here'}, None, me, PUBLIC, everyone) == PUBLIC
    assert _note_audience(note, _origin('private:9'), None, PUBLIC, everyone) == Audience.nowhere()  # no Discord user id to share as
    # D-028: a public origin not readable by everyone now reaches nowhere, as the runtime's `said_to_everyone` drops it
    assert _note_audience(note, _origin('public:556'), me, PUBLIC, narrow) == Audience.nowhere()
    assert _note_audience(note, _origin('public:556'), me, PUBLIC, everyone) == everyone('556')


# --- D-019: audience_of --------------------------------------------------------------------------------------------

def narrow(channel):
    return Audience.channel(ConversationId(f'public:{channel}'), everyone_can_read=False)


def said_in(world, channel):
    """Move the profile note's origin to `channel`, as saved from there; restores on exit."""
    import contextlib

    @contextlib.contextmanager
    def moved():
        store = world[2]
        with store.connection() as db:
            db.execute("UPDATE personal_notes SET origin=? WHERE evidence='i like jazz'", (f'public:{channel}',))
        try:
            yield
        finally:
            with store.connection() as db:
                db.execute("UPDATE personal_notes SET origin=? WHERE evidence='i like jazz'", (CONVERSATION,))

    return moved()


def test_a_channel_restricted_since_it_was_saved_gives_its_rows_the_restricted_audience(world):
    # E-4a's real `audience_of` answers a restricted audience for a channel it can't use, never None
    with said_in(world, OTHER_CHANNEL):
        ev = read(world, audience_of=narrowed(OTHER_CHANNEL), **ALL)
    assert ev.elsewhere and all(r.audience == narrow(OTHER_CHANNEL) for r in ev.elsewhere)
    assert all(SourceRef('channel', OTHER_CHANNEL) in r.sources for r in ev.elsewhere)
    assert not ev.elsewhere[0].audience.allows(PUBLIC)  # B-6 drops it for another channel
    notes = {n.value['evidence']: n for n in ev.personal_memory_notes}
    # a profile note said in a channel since restricted reaches nowhere, as the runtime drops it (D-028)
    assert notes['i like jazz'].audience == Audience.nowhere()
    assert SourceRef('channel', OTHER_CHANNEL) in notes['i like jazz'].sources
    assert notes['i love chess'].audience == PUBLIC  # a conversation note keeps the selection's


def test_an_unresolved_channel_gets_the_narrowest_audience_even_from_a_guard_that_answers_none(world):
    unknown = lambda channel: everyone(channel) if channel == CHANNEL else None  # noqa: E731
    with said_in(world, OTHER_CHANNEL):
        ev = read(world, audience_of=unknown, **ALL)
    assert all(r.audience == narrow(OTHER_CHANNEL) for r in ev.elsewhere)
    notes = {n.value['evidence']: n for n in ev.personal_memory_notes}
    assert notes['i like jazz'].audience == Audience.nowhere()
    assert narrow(CHANNEL).allows(narrow(CHANNEL)) and not narrow(CHANNEL).allows(PUBLIC)  # only that same channel


def test_a_confirmed_share_is_not_asked_of_discord(world):
    asked = []
    store = world[2]
    with store.connection() as db:  # the member moved a note in from a private chat: origin `private:`
        db.execute("UPDATE personal_notes SET origin='private:900' WHERE evidence='i like jazz'")
    try:
        ev = read(world, audience_of=lambda channel: asked.append(channel) or everyone(channel), **ALL)
    finally:
        with store.connection() as db:
            db.execute("UPDATE personal_notes SET origin=? WHERE evidence='i like jazz'", (CONVERSATION,))
    notes = {n.value['evidence']: n for n in ev.personal_memory_notes}
    assert notes['i like jazz'].audience == Audience.shared(UserId(USER))
    assert '900' not in asked


def test_audience_of_runs_on_the_loop_while_the_rows_are_wrapped(world, monkeypatch):
    calls, workers = [], []
    store = world[2]
    real = store.chat_context

    def spy(*a, **k):
        workers.append(threading.get_ident())
        return real(*a, **k)

    monkeypatch.setattr(store, 'chat_context', spy)
    read(world, audience_of=lambda channel: calls.append(threading.get_ident()) or everyone(channel), **ALL)
    assert calls and set(calls) == {threading.get_ident()}  # the loop's thread, never the worker's
    assert not set(calls) & set(workers)


# --- acceptance 6, 7 and 9, and the refusals ------------------------------------------------------------------------

def test_the_store_read_runs_off_the_loop(world, monkeypatch):
    seen = []
    store = world[2]
    real = store.chat_context

    def spy(*a, **k):
        seen.append(threading.get_ident())
        return real(*a, **k)

    monkeypatch.setattr(store, 'chat_context', spy)
    read(world)
    assert seen and threading.get_ident() not in seen


def test_the_routes_refusals_come_through_with_its_status(world):
    controller = world[0]
    with pytest.raises(ContextRefused) as caught:
        asyncio.run(State(controller).chat.context_evidence(body(guild_id='9999'), PUBLIC, everyone))
    assert caught.value.status == 403  # actor() / chat_scope() ran: no re-implemented validator
    with pytest.raises(ContextRefused) as caught:
        asyncio.run(State(controller).chat.context_evidence(body(channel_id='1'), PUBLIC, everyone))
    assert caught.value.status == 403


def test_the_facade_has_no_way_around_the_route(world):
    import inspect
    assert list(inspect.signature(Chat.context_evidence).parameters) == ['self', 'body', 'audience', 'audience_of']
    assert not hasattr(ReadSet, 'from_refs')


# --- acceptance 2: a held read -------------------------------------------------------------------------------------

def test_a_held_route_call_with_an_entry_point_admitted_meanwhile_is_retried_never_stale_at_a_current_epoch(world, monkeypatch, loop_epochs):
    controller = world[0]
    started, release, calls = asyncio.Event(), asyncio.Event(), []
    real = Chat._route

    async def held(self, path, req):
        calls.append(1)
        started.set()
        if len(calls) == 1:
            await release.wait()
        return await real(self, path, req)

    monkeypatch.setattr(Chat, '_route', held)

    async def go():
        task = asyncio.create_task(State(controller).chat.context_evidence(body(), PUBLIC, everyone))
        await started.wait()
        with pytest.raises(NotImplementedError):
            await epochs.clear_chats(UserId(USER))  # admitted while the route call is held
        loop_epochs.bump([SourceRef('member', USER), SourceRef('server_memory', GUILD)])  # what its body will move
        release.set()
        return await task

    ev = asyncio.run(go())
    assert len(calls) == 2  # retried: the read, not the turn
    rs = ReadSet.of(readables(ev))
    assert (SourceRef('member', USER), 1) in rs.pairs  # at the epoch current when it was wrapped
    epochs.validate(rs)


def test_a_read_that_keeps_being_overtaken_raises_stale(world, monkeypatch):
    controller = world[0]
    calls = []
    real = Chat._route

    async def moving(self, path, req):
        calls.append(1)
        out = await real(self, path, req)
        with pytest.raises(NotImplementedError):
            await epochs.withdraw_message('1')
        return out

    monkeypatch.setattr(Chat, '_route', moving)
    with pytest.raises(Stale) as caught:
        asyncio.run(State(controller).chat.context_evidence(body(), PUBLIC, everyone))
    assert len(calls) == 3 and caught.value.refs == frozenset()  # no describe ran (SF1)


# --- acceptance 1: coverage, one test per (part, entry point) ----------------------------------------------------

U, F, G = SourceRef('member', USER), SourceRef('member', FRIEND), SourceRef('server_memory', GUILD)
CONV, OTHER = SourceRef('channel', CHANNEL), SourceRef('channel', OTHER_CHANNEL)


def moved(ev, name, field, index=None):
    """What each entry point's body will move (the tests stand in for the M2 bodies; A-3b's table): the refs it bumps."""
    row = (getattr(ev, field) if index is None else getattr(ev, field)[index])
    ids = {s.kind: s for s in row.sources if s.kind in ('message', 'saved_answer')}
    table = {
        'erase_member(speaker)': [U, G],  # every guild: erasure isn't guild-scoped
        'erase_member(friend)': [F, G],
        'erase_member(approver)': [SourceRef('member', '9'), G],
        'memory_off(speaker)': [U],
        'memory_off(friend)': [F],
        'narrow_consent(speaker)': [U],
        'remove_note(speaker)': [U],  # a note edit advances the member's revision (`cleared` -> advance_revision)
        'clear_chats(speaker)': [U, G],
        'clear_summary(speaker)': [SourceRef('summary_generation', USER), G],
        'forget_fact': [G],
        'clear_member_growth': [G],
        'withdraw_saved': [ids.get('saved_answer', G), G],
        'withdraw_message': [ids.get('message', G)],
        'withdraw_turn': [ids.get('message', G)],  # a turn goes with its source message; the row has no id of its own
        'withdraw_channel(here)': [CONV],
        'withdraw_channel(elsewhere)': [OTHER],
        'channel_scope_changed(here)': [CONV],
        'channel_scope_changed(elsewhere)': [OTHER],
    }
    return table[name]


PRIVACY = ['erase_member(speaker)', 'memory_off(speaker)', 'narrow_consent(speaker)', 'remove_note(speaker)', 'clear_chats(speaker)']
HERE = ['withdraw_channel(here)', 'channel_scope_changed(here)']
COVERS = {
    ('facts', None): ['erase_member(approver)', 'forget_fact'],
    ('pending', None): [*PRIVACY, 'memory_off(friend)', 'erase_member(friend)', 'withdraw_turn', 'withdraw_message', 'withdraw_saved',
                        'clear_summary(speaker)', *HERE],
    ('loops', None): [*PRIVACY, 'clear_summary(speaker)', *HERE],
    ('web_research', None): [*PRIVACY, *HERE],
    ('requests', None): [*PRIVACY, 'erase_member(friend)'],
    ('revision', None): PRIVACY,
    ('turns', 3): [*PRIVACY, 'memory_off(friend)', 'erase_member(friend)', 'withdraw_turn', 'withdraw_message', 'withdraw_saved',
                   'clear_summary(speaker)', *HERE],
    ('turns', 2): ['withdraw_turn', 'withdraw_message'],  # the burst's source message
    ('elsewhere', 0): [*PRIVACY[:1], 'memory_off(speaker)', 'withdraw_message', 'withdraw_channel(elsewhere)',
                       'channel_scope_changed(elsewhere)'],
    ('personal_memory', None): PRIVACY[1:4],
    ('personal_memory_notes', 0): [*PRIVACY, 'withdraw_message', 'withdraw_turn', 'clear_member_growth', *HERE],
    ('personal_memory_notes', 1): [*PRIVACY, 'clear_member_growth', *HERE],  # the conversation note
    ('profile_origins', 0): [*PRIVACY, 'withdraw_message', 'clear_member_growth', *HERE],
    ('note_sources', 0): [*PRIVACY, 'withdraw_message', 'clear_member_growth', *HERE],
    ('member_summary', None): ['clear_summary(speaker)', *PRIVACY[:4]],
}
PAIRS = [(part, name) for part, names in COVERS.items() for name in names]


def element(ev, field, index):
    value = getattr(ev, field)
    return value if index is None else value[index]


@pytest.mark.parametrize('part,name', PAIRS, ids=lambda x: str(x))
def test_each_entry_point_that_can_remove_a_row_makes_its_part_stale(world, loop_epochs, part, name):
    field, index = part
    ev = read(world, **ALL)
    if field == 'personal_memory_notes' and index == 1:  # the conversation note: its own audience, no origin
        assert ev.personal_memory_notes[1].value['scope'] == 'here'
    row = element(ev, field, index)
    rs = ReadSet.of([row])
    epochs.validate(rs)  # fresh
    if name.startswith('channel_scope_changed'):  # this one is real today
        channel = CHANNEL if '(here)' in name else OTHER_CHANNEL
        asyncio.run(epochs.channel_scope_changed(ChannelId(channel)))
    else:
        loop_epochs.bump(moved(ev, name, field, index))
    with pytest.raises(Stale):
        epochs.validate(rs)


@pytest.mark.parametrize('part', list(COVERS), ids=str)
def test_an_unrelated_member_does_nothing_to_a_part(world, loop_epochs, part):
    ev = read(world, **ALL)
    rs = ReadSet.of([element(ev, *part)])
    store = world[2]
    store.save_chat(GUILD, CONVERSATION, '303', 0, 'hello there', 'okay', 'm', 'high', source=src(1, user='303'), provenance=[])
    loop_epochs.bump([SourceRef('member', '303'), SourceRef('message', '1'), SourceRef('channel', '1'),
                      SourceRef('summary_generation', '303'), SourceRef('saved_answer', 'x')])  # an unrelated member's turn
    epochs.validate(rs)  # a turn is no withdrawal: nothing the speaker's parts carry moved


# --- D-021: the floor, and the in-slice fixes ---------------------------------------------------------------------

OTHER_CONV = 'public:' + OTHER_CHANNEL
THREAD = '999'


def test_every_part_carries_the_floor_and_the_conversations_its_rows_came_from(world):
    ev = read(world, **ALL)
    floor = {SourceRef('member', USER), SourceRef('server_memory', GUILD)}
    for r in readables(ev):
        assert floor <= r.sources and any(s.kind == 'conversation_memory' for s in r.sources), r
    memory = lambda r: {s.id for s in r.sources if s.kind == 'conversation_memory'}  # noqa: E731
    assert all(memory(r) == {OTHER_CONV} for r in ev.elsewhere)
    assert memory(ev.pending) == memory(ev.turns[0]) == memory(ev.facts) == {CONVERSATION}
    assert memory(ev.member_summary) == {CONVERSATION}  # its origin
    notes = {n.value['evidence']: n for n in ev.personal_memory_notes}
    assert memory(notes['i like jazz']) == {CONVERSATION} and memory(notes['i love chess']) == {CONVERSATION}


def narrowed(*channels):
    def audience_of(channel):
        return Audience.channel(ConversationId(f'public:{channel}'), everyone_can_read=channel not in channels)

    return audience_of


def held_first_route(monkeypatch, then):
    """The first route call waits; `then()` runs while it does (on the loop), and the call is released after."""
    started, release, calls = asyncio.Event(), asyncio.Event(), []
    real = Chat._route

    async def held(self, path, req):
        calls.append(1)
        if len(calls) == 1:
            started.set()
            await release.wait()
        return await real(self, path, req)

    monkeypatch.setattr(Chat, '_route', held)
    return started, release, calls


def test_B1_a_selection_restricted_during_the_read_is_stale_never_relabelled(world, monkeypatch):
    controller = world[0]
    live = {'audience_of': narrowed()}
    started, release, calls = held_first_route(monkeypatch, None)

    async def go():
        task = asyncio.create_task(State(controller).chat.context_evidence(
            body(), PUBLIC, lambda channel: live['audience_of'](channel)))
        await started.wait()
        live['audience_of'] = narrowed(CHANNEL)  # the selected channel is restricted meanwhile
        await epochs.channel_scope_changed(ChannelId(CHANNEL))
        release.set()
        return await task

    with pytest.raises(Stale) as caught:
        asyncio.run(go())
    assert SourceRef('channel', CHANNEL) in caught.value.refs


def test_B1_an_unresolved_selection_is_stale_and_a_dm_selection_is_unchanged(world):
    for unresolved in (narrowed(CHANNEL), lambda channel: None):  # E-4a's restricted answer, and the None guard
        with pytest.raises(Stale) as caught:
            read(world, audience_of=unresolved)
        assert caught.value.refs == {SourceRef('channel', CHANNEL)}
    dm = Audience.dm(UserId(USER), ConversationId('private:900'))
    read(world, dm, audience_of=lambda channel: None, conversation_id='private:900')  # not compared


def test_B1_compares_the_conversation_not_the_channel_id(world):
    """In a thread, `channel_id` is the parent and `conversation_id` is `public:<thread>`."""
    audience = Audience.channel(ConversationId('public:' + THREAD), everyone_can_read=True)
    parent_restricted = narrowed(CHANNEL)
    read(world, audience, audience_of=parent_restricted, conversation_id='public:' + THREAD)  # no Stale
    with pytest.raises(Stale) as caught:
        read(world, audience, audience_of=narrowed(THREAD), conversation_id='public:' + THREAD)
    assert caught.value.refs == {SourceRef('channel', THREAD)}


def test_B2_a_summary_from_a_restricted_origin_is_not_allowed_in_another_open_channel(world):
    elsewhere = Audience.channel(ConversationId(OTHER_CONV), everyone_can_read=True)
    ev = read(world, elsewhere, audience_of=narrowed(CHANNEL), conversation_id=OTHER_CONV, channel_id=OTHER_CHANNEL, **ALL)
    summary = ev.member_summary
    assert summary.audience == Audience.nowhere()  # a restricted origin: the runtime shows it nowhere else (D-024)
    assert not summary.audience.allows(elsewhere) and not summary.audience.allows(narrow(CHANNEL))
    assert SourceRef('channel', CHANNEL) in summary.sources and SourceRef('conversation_memory', CONVERSATION) in summary.sources
    # open origin: the selection's audience
    assert read(world, elsewhere, conversation_id=OTHER_CONV, channel_id=OTHER_CHANNEL, **ALL).member_summary.audience == elsewhere


def test_B2_restricting_the_origin_after_the_read_makes_the_summary_stale(world):
    ev = read(world, **ALL)
    epochs.validate(ReadSet.of([ev.member_summary]))
    asyncio.run(epochs.channel_scope_changed(ChannelId(CHANNEL)))
    with pytest.raises(Stale):
        epochs.validate(ReadSet.of([ev.member_summary]))


def test_B6_the_evidence_is_bound_to_the_request_the_route_validated(world, monkeypatch):
    request = body(**ALL)
    real = Chat._route

    async def mutating(self, path, req):
        out = await real(self, path, req)
        request.user_id = FRIEND  # the caller changes its own object after the route returns
        return out

    monkeypatch.setattr(Chat, '_route', mutating)
    ev = asyncio.run(State(world[0]).chat.context_evidence(request, PUBLIC, everyone))
    assert all(SourceRef('member', USER) in r.sources for r in readables(ev))
    assert SourceRef('member', FRIEND) not in ev.revision.sources


def test_B7_accepts_the_user_ids_the_route_accepts(world):
    ev = read(world, user_id='not-a-snowflake')  # the route answers 200
    assert raw(world[1], user_id='not-a-snowflake').status_code == 200
    assert all(SourceRef('member', 'not-a-snowflake') in r.sources for r in readables(ev))


def test_B7_an_unparseable_public_origin_is_the_unknown_case(world):
    store = world[2]
    with store.connection() as db:
        db.execute("UPDATE personal_notes SET origin='public:x' WHERE evidence='i like jazz'")
    try:
        assert raw(world[1], **ALL).status_code == 200
        ev = read(world, **ALL)
    finally:
        with store.connection() as db:
            db.execute("UPDATE personal_notes SET origin=? WHERE evidence='i like jazz'", (CONVERSATION,))
    note = next(n for n in ev.personal_memory_notes if n.value['evidence'] == 'i like jazz')
    assert note.audience == Audience.own(UserId(USER))
    assert SourceRef('conversation_memory', CONVERSATION) in note.sources  # the selected conversation's floor
    assert not any(s.kind == 'channel' and s.id == 'x' for s in note.sources)


def test_B8_a_controller_fault_is_a_domain_error_and_is_logged_without_its_message(world, monkeypatch, caplog):
    store = world[2]

    def broken(*a, **k):
        raise sqlite3.OperationalError('database is locked: a secret detail')

    monkeypatch.setattr(store, 'chat_context', broken)
    with caplog.at_level(logging.WARNING), pytest.raises(ContextUnavailable):
        read(world)
    assert any('500' in r.getMessage() for r in caplog.records)
    assert not any('secret detail' in r.getMessage() for r in caplog.records)


# --- correction round 3: the two label bugs, and `Audience.nowhere()` -----------------------------------------------

def summary_origins(world, origins):
    """The member summary's stored origins set to `origins`; restored on exit."""
    import contextlib

    @contextlib.contextmanager
    def moved():
        store = world[2]
        with store.connection() as db:
            db.execute('UPDATE fri_member_summaries SET origins=?', (json.dumps(origins),))
        try:
            yield
        finally:
            with store.connection() as db:
                db.execute('UPDATE fri_member_summaries SET origins=?', (json.dumps([CONVERSATION]),))

    return moved()


THIRD = '557'
OPEN_THIRD = Audience.channel(ConversationId('public:' + THIRD), everyone_can_read=True)


def read_in_third(world, origins, audience_of):
    with summary_origins(world, origins):
        return read(world, OPEN_THIRD, audience_of=audience_of, conversation_id='public:' + THIRD, channel_id=THIRD, **ALL)


def test_r3_a_summary_from_two_restricted_origins_reaches_neither(world):
    ev = read_in_third(world, [CONVERSATION, 'public:' + OTHER_CHANNEL], narrowed(CHANNEL, OTHER_CHANNEL))
    summary = ev.member_summary
    assert summary is not None
    for origin in (CONVERSATION, 'public:' + OTHER_CHANNEL):  # not in either origin, nor in the open third channel
        assert not summary.audience.allows(Audience.channel(ConversationId(origin), everyone_can_read=False)), origin
    assert not summary.audience.allows(OPEN_THIRD)
    assert {SourceRef('channel', CHANNEL), SourceRef('channel', OTHER_CHANNEL),
            SourceRef('conversation_memory', CONVERSATION), SourceRef('conversation_memory', 'public:' + OTHER_CHANNEL)} <= summary.sources


def test_r3_a_summary_with_a_private_or_unparseable_origin_reaches_nowhere(world):
    for origins in (['private:900'], [CONVERSATION, 'private:900'], ['not-a-conversation'], [CONVERSATION, 7]):
        summary = read_in_third(world, origins, everyone).member_summary
        assert summary.audience == Audience.nowhere(), origins
        assert not summary.audience.allows(OPEN_THIRD)
    private = read_in_third(world, ['private:900'], everyone).member_summary  # a private origin still names its conversation
    assert SourceRef('conversation_memory', 'private:900') in private.sources


def test_r3_a_summary_from_a_channel_the_guild_cant_resolve_reaches_nowhere(world):
    unknown = lambda channel: None if channel == OTHER_CHANNEL else everyone(channel)  # noqa: E731
    summary = read_in_third(world, [CONVERSATION, 'public:' + OTHER_CHANNEL], unknown).member_summary
    assert summary.audience == Audience.nowhere()  # E-4a answers a channel of another guild as not everyone-readable


def test_r3_a_summary_keeps_the_selections_audience_only_while_every_origin_is_open(world):
    assert read_in_third(world, [CONVERSATION, 'public:' + OTHER_CHANNEL], everyone).member_summary.audience == OPEN_THIRD
    # the runtime's `all()` over no origins is true, so an empty list keeps the selection's audience
    assert read_in_third(world, [], narrowed(CHANNEL, OTHER_CHANNEL)).member_summary.audience == OPEN_THIRD


def test_r3_a_profile_note_of_a_nonnumeric_user_takes_its_origins_live_audience(tmp_path):
    controller, client, store = make(tmp_path)
    user = 'legacy-member'  # the route takes any string as a user id
    store.save_chat(GUILD, 'public:' + OTHER_CHANNEL, user, 0, 'i like dub', 'okay', 'm', 'high', provenance=[], source=None,
                    audience='server', notes=[{'category': 'music', 'evidence': 'i like dub'}])
    world = (controller, client, store)
    assert raw(client, user_id=user, profiles=True).status_code == 200
    open_here = Audience.channel(ConversationId(CONVERSATION), everyone_can_read=True)
    ev = read(world, open_here, audience_of=narrowed(OTHER_CHANNEL), user_id=user, profiles=True)
    notes = [n for n in ev.personal_memory_notes if n.value['evidence'] == 'i like dub']
    assert notes and all(not n.audience.allows(open_here) for n in notes)  # not delivered in the open channel
    assert all(n.audience == Audience.nowhere() for n in notes)  # restricted now: nowhere (D-028)
    assert all(SourceRef('channel', OTHER_CHANNEL) in n.sources for n in notes)


def test_r3_a_note_with_no_typed_user_and_no_public_origin_reaches_nowhere():
    me = None
    say = lambda origin, scope='server': _note_audience({'scope': scope}, _origin(origin), me, PUBLIC, everyone)  # noqa: E731
    assert say('private:9') == Audience.nowhere()  # a Share needs a typed owner to be shared by
    assert say(None) == Audience.nowhere() and say('nonsense') == Audience.nowhere()
    assert say('public:555') == everyone('555')  # the origin decides before the user id does
    assert say('private:9', scope='here') == PUBLIC  # a conversation note keeps the selection's
