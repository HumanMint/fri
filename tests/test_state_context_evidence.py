"""`state.chat.context_evidence` (A-3b slice 1, D-016/D-017): parity with the route, the kernel's fenced read, the
per-part sources and the audiences. Synthetic data, C's ids (tests/state_world.py)."""

import asyncio
import itertools
import json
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
from fri.state.context_evidence import PLAIN
from fri.state.errors import ContextRefused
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
    from fri.state.context_evidence import _origin_audience
    me = UserId(USER)
    note = {'scope': 'server'}
    assert _origin_audience(note, 'private:9', me, PUBLIC, everyone) == Audience.shared(me)  # Share: not asked of Discord
    assert _origin_audience(note, None, me, PUBLIC, everyone) == Audience.own(me)
    assert _origin_audience(note, 'public:x', me, PUBLIC, everyone) == Audience.own(me)
    assert _origin_audience({'scope': 'here'}, None, me, PUBLIC, everyone) == PUBLIC


# --- D-019: audience_of --------------------------------------------------------------------------------------------

def narrow(channel):
    return Audience.channel(ConversationId(f'public:{channel}'), everyone_can_read=False)


def test_a_channel_restricted_since_it_was_saved_gives_its_rows_the_restricted_audience(world):
    restricted = lambda channel: narrow(channel) if channel == OTHER_CHANNEL else everyone(channel)  # noqa: E731
    ev = read(world, audience_of=restricted, **ALL)
    assert ev.elsewhere and all(r.audience == narrow(OTHER_CHANNEL) for r in ev.elsewhere)
    assert all(SourceRef('channel', OTHER_CHANNEL) in r.sources for r in ev.elsewhere)
    assert not ev.elsewhere[0].audience.allows(PUBLIC)  # B-6 drops it for another channel
    restricted = lambda channel: narrow(channel)  # noqa: E731
    notes = {n.value['evidence']: n for n in read(world, audience_of=restricted, **ALL).personal_memory_notes}
    assert notes['i like jazz'].audience == narrow(CHANNEL)  # a profile note said in a channel since restricted
    assert SourceRef('channel', CHANNEL) in notes['i like jazz'].sources
    assert notes['i love chess'].audience == PUBLIC  # a conversation note keeps the selection's


def test_an_unresolved_channel_gets_the_narrowest_audience(world):
    ev = read(world, audience_of=lambda channel: None, **ALL)
    assert all(r.audience == narrow(OTHER_CHANNEL) for r in ev.elsewhere)
    notes = {n.value['evidence']: n for n in ev.personal_memory_notes}
    assert notes['i like jazz'].audience == narrow(CHANNEL)
    assert narrow(CHANNEL).allows(narrow(CHANNEL)) and not narrow(CHANNEL).allows(PUBLIC)  # only that same channel


def test_a_confirmed_share_is_not_asked_of_discord(world):
    asked = []
    store = world[2]
    with store.connection() as db:  # the member moved a note in from a private chat: origin `private:`
        db.execute("UPDATE personal_notes SET origin='private:900' WHERE evidence='i like jazz'")
    try:
        ev = read(world, audience_of=lambda channel: asked.append(channel) or None, **ALL)
    finally:
        with store.connection() as db:
            db.execute("UPDATE personal_notes SET origin=? WHERE evidence='i like jazz'", (CONVERSATION,))
    notes = {n.value['evidence']: n for n in ev.personal_memory_notes}
    assert notes['i like jazz'].audience == Audience.shared(UserId(USER))
    assert CHANNEL not in asked  # only the elsewhere row's channel was asked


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
    assert len(calls) == 3 and SourceRef('server_memory', GUILD) in caught.value.refs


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
