"""D-021's proof: every store path that removes, retires or hides a row, with the M2 bump the amendment specifies
simulated, makes the earlier evidence stale. Each scenario does a real store action, finds which parts of the
route's own answer changed, and requires the evidence for exactly those rows to fail `epochs.validate`. Sol's
round-1 cases (B3, B4) are rows here."""

import asyncio
import json
import threading
import time

import pytest
from state_world import (
    CHANNEL,
    CONVERSATION,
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
from fri.kernel.ids import ConversationId
from fri.state.facade import State

ALL = dict(profiles=True, summaries=True, sources=True, dependencies=True)
OTHER = 'public:' + OTHER_CHANNEL
PUBLIC = Audience.channel(ConversationId(CONVERSATION), everyone_can_read=True)
U, F, G = SourceRef('member', USER), SourceRef('member', FRIEND), SourceRef('server_memory', GUILD)
MEMORY = SourceRef('conversation_memory', CONVERSATION)


def mem(conversation):
    return SourceRef('conversation_memory', conversation)


def msg(mid):
    return SourceRef('message', mid)


@pytest.fixture(autouse=True)
def loop_epochs(monkeypatch):
    source = epochs.MemoryEpochs()
    monkeypatch.setattr(epochs, '_source', source)
    monkeypatch.setattr(epochs, '_thread', threading.get_ident())
    return source


def everyone(channel):
    return Audience.channel(ConversationId(f'public:{channel}'), everyone_can_read=True)


def rows(ev, field):
    value = getattr(ev, field)
    return list(value) if isinstance(value, tuple) else [value]


def needing_stale(before, after):
    """(field, index) of every piece of the old evidence the store's change removed, retired or hid."""
    out = []
    for key, old in before.items():
        new = after.get(key)
        if old == new or key in ('profile_origins', 'note_sources'):
            continue
        if key in ('turns', 'elsewhere'):
            out += [(key, i) for i, row in enumerate(old) if row not in new]
        elif key == 'personal_memory':
            gone = [i for i, note in enumerate(old['notes']) if note not in new['notes']]
            out += [(f, i) for i in gone for f in ('personal_memory_notes', 'profile_origins', 'note_sources')]
            if {k: v for k, v in old.items() if k != 'notes'} != {k: v for k, v in new.items() if k != 'notes'}:
                out.append(('personal_memory', None))
        else:
            out.append((key, None))
    return out


def run(tmp_path, prepare, action, bump, expect, flags=ALL):
    controller, client, store = make(tmp_path)
    seed(store, client)
    ctx = prepare(store, client) or {}
    before = raw(client, **flags).json()
    ev = asyncio.run(State(controller).chat.context_evidence(body(**flags), PUBLIC, everyone))
    action(store, client, before, ctx)
    after = raw(client, **flags).json()
    needed = needing_stale(before, after)
    assert {'personal_memory' if k == 'personal_memory_notes' else k for k, _ in needed} >= set(expect), (expect, needed)  # the case reproduces: the store really changed it
    bumped = bump(before, ctx)
    if bumped:
        epochs._source.bump(bumped)
    for field, index in needed:
        if getattr(ev, field) is None:  # a part the flags left out
            continue
        row = rows(ev, field)[0 if index is None else index]
        with pytest.raises(Stale):
            epochs.validate(ReadSet.of([row]))


def turn_id(before, text, field='turns'):
    return next(t['source']['id'] for t in before[field] if t['input'] == text)


def burst_turn(store, client):
    first, final = src(9), src(8)
    store.save_chat(GUILD, CONVERSATION, USER, 0, 'look up chess castling rules', 'okay', 'm', 'high', source=final,
                    provenance=[], burst=[{'source': first, 'text': 'hey'}, {'source': final, 'text': 'look up chess castling rules'}],
                    clarification={'goal': 'web', 'question': 'which edition?', 'topic': 'chess'})
    return {'first': first['id'], 'final': final['id']}


def carried(store, client, conversation=CONVERSATION):
    x = '1578000000000000555'
    store.save_chat(GUILD, conversation, USER, 0, 'what did that say', 'okay', 'm', 'high', source=src(7), provenance=[],
                    drew_on=[x])
    return {'x': x}


def friend_dependents(store, client):
    """A request that drew on the friend, and a game night they voted in."""
    store.request(GUILD, USER, '1578000000000000777', '', 'add a trivia command', provenance=[{'user_id': FRIEND, 'revision': 0}])
    now = time.time()
    with store.connection() as db:
        db.execute("INSERT INTO fri_plans(id,guild_id,user_id,channel_id,title,slots,timezone,state,revision,source_id,payload,"
                   "created,expires) VALUES ('p1',?,?,?,'trivia night',?,'UTC','open',0,'1578000000000000778','x',?,?)",
                   (GUILD, USER, CHANNEL, json.dumps([now + 3600, now + 7200]), now, now + 86400))
        db.execute("INSERT INTO fri_plan_votes VALUES ('p1',?,'[0]','going')", (FRIEND,))


def note_id(store, evidence):
    with store.connection() as db:
        return db.execute('SELECT id FROM personal_notes WHERE evidence=?', (evidence,)).fetchone()[0]


SCENARIOS = {
    # message withdrawals: message + the conversation's memory
    'withdraw_turn': (lambda s, c: None,
                      lambda s, c, b, x: s.withdraw_turn(GUILD, CONVERSATION, USER, turn_id(b, 'i like jazz lol')),
                      lambda b, x: [msg(turn_id(b, 'i like jazz lol')), MEMORY], ['turns'], ALL),
    'B3 a note removed by a message withdrawal, sources off': (
        lambda s, c: None,
        lambda s, c, b, x: s.withdraw_turn(GUILD, CONVERSATION, USER, turn_id(b, 'i like jazz lol')),
        lambda b, x: [msg(turn_id(b, 'i like jazz lol')), MEMORY], ['personal_memory'], {**ALL, 'sources': False}),
    'B3 an elsewhere row removed by a message withdrawal, sources off': (
        lambda s, c: {'m': raw(c, **ALL).json()['elsewhere'][0]['messages'][0]},
        lambda s, c, b, x: s.withdraw_turn(GUILD, OTHER, USER, x['m']),
        lambda b, x: [msg(x['m']), mem(OTHER)], ['elsewhere'], {**ALL, 'sources': False}),
    "B3 a burst's first message removes the pending question keyed to the final one": (
        burst_turn, lambda s, c, b, x: s.withdraw_turn(GUILD, CONVERSATION, USER, x['first']),
        lambda b, x: [msg(x['first']), MEMORY], ['turns', 'pending'], ALL),
    "B3 a message a later turn carried is deleted": (
        carried, lambda s, c, b, x: s.withdraw_saved(GUILD, [x['x']], deleted=True),
        lambda b, x: [msg(x['x']), MEMORY], ['turns'], ALL),
    "B3 the same, said in another channel: withdraw_saved's own server_memory": (
        carried, lambda s, c, b, x: s.withdraw_saved(GUILD, [x['x']], deleted=True),
        lambda b, x: [msg(x['x']), mem(OTHER), G], ['turns'], ALL),
    'B4 another member turns memory off': (
        lambda s, c: friend_dependents(s, c), lambda s, c, b, x: s.personal_control(FRIEND, 'disable'),
        lambda b, x: [F, G], ['requests', 'loops'], ALL),
    # privacy changes
    'memory_off(speaker)': (lambda s, c: None, lambda s, c, b, x: s.personal_control(USER, 'disable'),
                            lambda b, x: [U, G], ['turns'], ALL),
    'erase_member(speaker)': (lambda s, c: None, lambda s, c, b, x: s.erase_user(USER), lambda b, x: [U, G], ['turns'], ALL),
    'erase_member(friend)': (lambda s, c: friend_dependents(s, c), lambda s, c, b, x: s.erase_user(FRIEND),
                             lambda b, x: [F, G], ['requests', 'loops'], ALL),
    'clear_chats(speaker)': (lambda s, c: None, lambda s, c, b, x: s.clear_chats(USER), lambda b, x: [U, G], ['turns'], ALL),
    'remove_note(speaker)': (
        lambda s, c: None,
        lambda s, c, b, x: __import__('fri.state.fri_memory_store', fromlist=['edit']).edit(
            s, GUILD, CONVERSATION, USER, note_id(s, 'i love chess'), 0, src(1), 'remove'),
        lambda b, x: [U], ['personal_memory'], ALL),
    'forget_fact': (lambda s, c: None,
                    lambda s, c, b, x: s.forget(s.memories(GUILD)[0]['id'], GUILD, '9'),
                    lambda b, x: [G], ['facts'], ALL),
    # channels and summaries
    'withdraw_channel(elsewhere)': (
        lambda s, c: None, lambda s, c, b, x: __import__('fri.state.fri_channel_withdrawal', fromlist=['withdraw']).withdraw(
            s, GUILD, [OTHER_CHANNEL]),
        lambda b, x: [SourceRef('channel', OTHER_CHANNEL), mem(OTHER)], ['elsewhere'], ALL),
    'withdraw_channel(here)': (
        lambda s, c: None, lambda s, c, b, x: __import__('fri.state.fri_channel_withdrawal', fromlist=['withdraw']).withdraw(
            s, GUILD, [CHANNEL]),
        lambda b, x: [SourceRef('channel', CHANNEL), MEMORY], ['turns', 'pending'], ALL),
    'clear_summary': (
        lambda s, c: None, lambda s, c, b, x: _drop_summary(s),
        lambda b, x: [SourceRef('summary_generation', USER), G], ['member_summary'], ALL),
    'M2 list: pending cancellation': (
        lambda s, c: None,
        lambda s, c, b, x: c.post('/chat/pending/cancel', headers={'Authorization': 'Bearer ' + 'fri-' + 'x' * 32}, json={
            'guild_id': GUILD, 'user_id': USER, 'channel_id': CHANNEL, 'conversation_id': CONVERSATION,
            'source': src(1), 'input': 'never mind'}).raise_for_status(),
        lambda b, x: [MEMORY], ['pending'], ALL),
}


def _drop_summary(store):
    from fri.state.fri_member_summary import drop
    with store.connection() as db:
        drop(db, GUILD, USER)


@pytest.mark.parametrize('name', list(SCENARIOS))
def test_every_removal_makes_the_evidence_it_removed_stale(tmp_path, name):
    prepare, action, bump, expect, flags = SCENARIOS[name]
    run(tmp_path, prepare, action, bump, expect, flags)

