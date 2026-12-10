"""gene #149 (2): a message withdrawn by its ID alone while nothing stored holds it yet still leaves a fence.

Fri asks about every edit and deletion it can't place by ID (fri #174). When nothing holds the message yet (a save that
carries it still on its way, or a learning batch reading it), the controller used to answer success and keep nothing, so
the save kept the words or the batch learned a note from them. Now a deletion keeps a fence holding only the guild, the
message ID, its time and its kind, for as long as the other fences last. So does an edit while a learning batch is in
flight, which is the only thing an edit's fence stops: a save of the member's own edited message is the rerun that
answers it as it reads now (fri #126), and Fri withdraws an old save that lands after it (fri #224). The fence names its
author when the controller knows who that is, from a ping's grant or a research permit, so their "forget me" removes it.
"""
import json
import time

import pytest
from fastapi.testclient import TestClient

from fri.state import store as controller
from fri.state.api import create_app
from fri.state.config import Settings
from fri.state.fri_agent_store import AgentStore
from fri.state.store import Conflict, Store
from state.test_fri_endings import source
from state.test_saved_withdrawal import withdraw_saved
from state.test_turn_withdrawal import MARKER

LIKE = 'i like lavender bicycles'


@pytest.fixture
def world(tmp_path):
    settings = Settings(tmp_path/'fences.sqlite3', '123', '9', 'runtime-'+'x'*32, 'worker-'+'x'*32,
                        'deploy-'+'x'*32, workshop_channel_id='50', fri_token='fri-'+'x'*32,
                        agent_channels='51,52', agent_history_channels='51', agent_role_id='admin',
                        test_guild_id='777', test_channel_id='78')
    client = TestClient(create_app(settings))
    client.settings = settings
    return client, client.app.state.store


def reply(store, *, user='30', drew_on=(), said=None, text='what did they mean'):
    said = said or source(age=2, user=user, channel='51')
    return store.save_chat('123', 'public:51', user, 0, text, 'about that: '+MARKER, 'model', 'high', source=said,
                           provenance=[{'user_id': '20', 'revision': 0}], drew_on=list(drew_on), verbatim=True)


def replies(store, user='30'):
    return [turn['reply'] for turn in store.chat_context('123', 'public:51', user)['turns']]


def notes(store, user='20'):
    return [note['evidence'] for note in store.chat_context('123', 'public:51', user)['personal_memory']['notes']]


def fences(store):
    with store.connection() as db:
        return sorted(tuple(row) for row in db.execute(
            'SELECT message_id,deleted,user_id,revision FROM chat_message_fences'))


def batch(client, store):
    """A learning batch claimed, reading two of member 20's messages; finish() completes it with a note from each."""
    agent = AgentStore(store, client.settings)
    agent.update({'enabled': True}, 0, '9')
    claim = agent.claim()
    taken, kept = source(age=200, channel='51'), source(age=190, channel='51')
    records = [{'id': taken['id'], 'user_id': '20', 'role_id': 'admin', 'revision': 0, 'text': LIKE,
                'at': time.time()-200},
               {'id': kept['id'], 'user_id': '20', 'role_id': 'admin', 'revision': 0,
                'text': 'i play chess on weekends', 'at': time.time()-190}]
    def finish():
        agent.finish(claim['id'], records, {'summary': 'chat', 'notes': [
            {'source_id': taken['id'], 'category': 'hobbies', 'evidence': LIKE},
            {'source_id': kept['id'], 'category': 'games', 'evidence': 'i play chess on weekends'}]},
            len(records), '100', False, {'input_tokens': 1, 'output_tokens': 1})
    return taken['id'], finish, claim


# The issue's orderings.

def test_a_reply_that_carried_a_nearby_message_deleted_before_its_save_landed_keeps_nothing(world):
    """Another member's message, in view for member 30's turn, deleted while that turn's save is on its way: nothing
    holds it yet, but the save that lands after keeps nothing, and a check of a turn carrying it refuses."""
    client, store = world
    nearby = source(age=30, channel='51')['id']
    assert withdraw_saved(client, nearby, deleted=True).json() == {'ok': True, 'removed': 0}
    with pytest.raises(Conflict):
        store.check_chat('30', 0, [{'user_id': '20', 'revision': 0}], guild_id='123', drew_on=[nearby])
    assert reply(store, drew_on=[nearby])['kept'] is False
    assert replies(store) == []


def test_a_members_own_message_deleted_before_its_save_landed_keeps_nothing(world):
    client, store = world
    said = source(age=5, channel='51')
    withdraw_saved(client, said['id'], deleted=True)
    with pytest.raises(Conflict):
        store.check_chat('20', 0, [], guild_id='123', messages=[said['id']])
    result = store.save_chat('123', 'public:51', '20', 0, LIKE, 'okay', 'model', 'high', source=said, provenance=[],
                             notes=[{'category': 'hobbies', 'evidence': LIKE}])
    assert result['kept'] is False and notes(store) == [] and replies(store, '20') == []


@pytest.mark.parametrize('deleted', [True, False], ids=['deleted', 'edited'])
def test_a_learning_batch_reading_a_message_withdrawn_by_id_learns_nothing_from_it(world, deleted):
    client, store = world
    taken, finish, _ = batch(client, store)
    assert withdraw_saved(client, taken, deleted=deleted).json() == {'ok': True, 'removed': 0}  # While it reads.
    finish()
    assert notes(store) == ['i play chess on weekends']


# What the fence doesn't do.

def test_an_edit_leaves_the_rerun_that_answers_it_as_it_reads_now(world):
    """An edit's fence never stops a save or check of the member's own message: that's Fri answering it again as
    edited, under the same ID. Not while a learning batch reads, either."""
    client, store = world
    said = source(age=5, channel='51')
    _, finish, _ = batch(client, store)  # In flight, so the edit leaves a fence.
    withdraw_saved(client, said['id'])
    assert [row[:2] for row in fences(store)] == [(said['id'], 0)]
    assert store.check_chat('20', 0, [], guild_id='123', messages=[said['id']]) == {'ok': True}
    result = store.save_chat('123', 'public:51', '20', 0, 'edited: '+LIKE, 'okay', 'model', 'high', source=said,
                             provenance=[])
    assert result.get('kept', True) is True and replies(store, '20') == ['okay']
    finish()


def test_an_edit_leaves_other_members_replies_that_carry_it(world):
    """Only a deletion retires a reply that carried the message (gene #150)."""
    client, store = world
    nearby = source(age=30, channel='51')['id']
    _, finish, _ = batch(client, store)
    withdraw_saved(client, nearby)
    assert reply(store, drew_on=[nearby]).get('kept', True) is True and replies(store) == ['about that: '+MARKER]
    finish()


# Whose it is, and how long it lasts.

def permit(store, message, user='20'):
    """A research permit for the turn answering `message`, as fri_research.start writes one."""
    with store.connection() as db:
        db.execute('INSERT INTO web_requests VALUES (?,?,?,?,?,?,?)',
                   ('123', 'public:51', user, message, 0, time.time(), 'lavender bicycles'))


def test_a_fence_names_its_author_when_known_and_their_forget_me_takes_it(world):
    client, store = world
    mine, theirs, nobodys = (source(age=age, channel='51')['id'] for age in (30, 20, 10))
    permit(store, mine)
    permit(store, theirs, user='40')
    withdraw_saved(client, mine, theirs, nobodys, deleted=True)
    assert fences(store) == sorted([(mine, 1, '20', 0), (theirs, 1, '40', 0), (nobodys, 1, None, None)])
    store.personal_control('20', 'disable')
    assert [row[0] for row in fences(store)] == sorted([theirs, nobodys])
    assert [row[0] for row in fences(Store(store.path))] == sorted([theirs, nobodys])


def test_a_known_author_with_memory_off_gets_no_fence(world):
    """Nothing new is written about a member with memory off (gene #145)."""
    client, store = world
    mine = source(age=30, channel='51')['id']
    store.personal_control('20', 'disable')
    permit(store, mine)  # After, since "forget me" erases permits too.
    withdraw_saved(client, mine, deleted=True)
    assert fences(store) == []


def test_a_fence_goes_once_its_authors_revision_moved_at_start(world):
    """An older controller's "forget me" moves the author's revision but leaves this table: the next start drops their
    fences, and keeps the rest."""
    client, store = world
    mine, nobodys = source(age=30, channel='51')['id'], source(age=20, channel='51')['id']
    permit(store, mine)
    withdraw_saved(client, mine, nobodys, deleted=True)
    with store.connection() as db:
        db.execute('BEGIN IMMEDIATE')
        store.advance_revision(db, '20')
    assert [row[0] for row in fences(Store(store.path))] == [nobodys]


def test_a_fence_lasts_a_week_and_their_number_is_bounded(world, monkeypatch):
    client, store = world
    old = source(age=30, channel='51')['id']
    with store.connection() as db:
        db.execute('INSERT INTO chat_message_fences(guild_id,message_id,at,deleted) VALUES (?,?,?,1)',
                   ('123', old, time.time()-controller.WITHDRAWN_SECONDS-1))
    assert reply(store, drew_on=[old]).get('kept', True) is True  # Expired: as if there were none.
    monkeypatch.setattr(controller, 'MESSAGE_FENCES', 3)
    ids = [source(age=age, channel='51')['id'] for age in (50, 40, 30, 20, 10)]
    for i in ids:
        withdraw_saved(client, i, deleted=True)
    assert [row[0] for row in fences(store)] == sorted(ids[-3:])  # The newest kept.


def test_nothing_it_keeps_holds_the_words(world):
    client, store = world
    nearby = source(age=30, channel='51')['id']
    permit(store, nearby)
    withdraw_saved(client, nearby, deleted=True)
    with store.connection() as db:
        rows = [dict(row) for row in db.execute('SELECT * FROM chat_message_fences')]
    assert set(rows[0]) == {'guild_id', 'message_id', 'at', 'deleted', 'user_id', 'revision'}
    assert 'lavender' not in json.dumps(rows) and MARKER not in json.dumps(rows)


OLDER_PRIVACY_CHANGE = "INSERT INTO chat_revisions VALUES ('20',1) ON CONFLICT(user_id) DO UPDATE SET revision=revision+1"


@pytest.mark.parametrize('change', ['clear chats', 'older controller'])
def test_a_named_fence_goes_the_moment_its_authors_revision_moves(world, change):
    """Review of gene #159 (round 1): clearing their chats here, or an older controller's privacy change in a rollback
    window, moves the author's revision; the database's own triggers (gene #160) take their fences at once, not at the
    next start. Fences naming nobody, or someone else, stay."""
    client, store = world
    mine, theirs, nobodys = (source(age=age, channel='51')['id'] for age in (30, 20, 10))
    permit(store, mine)
    permit(store, theirs, user='40')
    withdraw_saved(client, mine, theirs, nobodys, deleted=True)
    if change == 'clear chats':
        store.clear_chats('20')
    else:
        with store.connection() as db:
            db.execute(OLDER_PRIVACY_CHANGE)
    assert [row[0] for row in fences(store)] == sorted([theirs, nobodys])


OLDER_HEARTBEAT = "INSERT OR REPLACE INTO gene_runtime_health VALUES (1,?,'{}')"


AGENT_STATE = "INSERT INTO agent_state VALUES ('probe','1') ON CONFLICT(key) DO UPDATE SET value=excluded.value"
# The older controller's own statements for a member's chat session in a space, and a model call's usage receipt.
SESSION = ("INSERT INTO agent_sessions VALUES ('30','public:51',?,1,0) ON CONFLICT(user_id,space) "
           "DO UPDATE SET started=excluded.started,turns=excluded.turns,until=excluded.until")
USAGE = "INSERT OR IGNORE INTO chat_usage VALUES (?,'model','high','completed',?,1,0,1,0)"
OLDER = {'heartbeat': (OLDER_HEARTBEAT, lambda: (time.time(),)), 'agent state': (AGENT_STATE, tuple),
         'agent state again': (AGENT_STATE, tuple), 'session': (SESSION, lambda: (time.time(),)),
         'session again': (SESSION, lambda: (time.time(),)), 'usage': (USAGE, lambda: ('a'*32, time.time()))}


# gene #163: count eviction never drops a fence an active learning batch still needs.

# gene #182: a fence written while the clock is set back still stops the batch in flight.

# Review rounds 1-4 of #192: an older controller's ways out of a malformed claim. Its claim() subtracts the claim's
# time (8aad087, 34dbbb3), so one it can't read raises there before the interruption report, and its error finish is
# that claim's only way out; and SQLite reads a repeated key's first value where Python reads its last. #182's
# triggers, like #177's, only mark a claim invalidated, which never stops a finish or an interruption clearing it.

FENCES = pytest.mark.parametrize('fence', ['', 'expired', 'before'])


