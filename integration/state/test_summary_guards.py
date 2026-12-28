"""What a member's summary is built from, who may see or change it, when it goes, and what rests on it.
Ported from Gene's controller tests."""

import time

import pytest

from fri.state.fri_member_summary import NEXT, TTL, claim, ready, recheck
from fri.state.fri_memory_store import edit, entries
from fri.state.store import Store
from state.test_api import headers
from state.test_fri_endings import source
from state.test_fri_erasure_clock import gene_clock
from state.test_saved_dependencies import SAID, THEIRS, dm, reminder, rows, work, written
from state.test_summary_dependencies import depending, repeated, saved_reply
from state.test_summary_generation_retention import summarized
from state.test_summary_holds import answered, held_back
from state.test_summary_rollback_window import rebuilding
from state.test_turn_withdrawal import (
    MARKER,
    background,
    built,
    check,
    claimed,
    finish,
    post_turn,
    readable,
    save,
    summary,
    summary_generation_now,
    turn,
    withdraw,
)

ASH = {'user_id': '30', 'revision': 0}
MINE = {**THEIRS, 'user_id': '20', 'summaries': True}
OWN = 'they like quiet evenings'


def settled(store, *said):
    """Exchanges of member 20's, all old enough to build from: (text, conversation, what save_chat is told)."""
    ids = [save(store, text, conversation=conversation, age=7300, **extra) for text, conversation, extra in said]
    with store.connection() as db:
        db.execute('UPDATE chat_turns SET at=?', (time.time()-7000,))
    return ids


def due(agent):
    """The next build offered, whoever had one today."""
    with agent.store.connection() as db:
        agent.put(db, NEXT, 0)
        db.execute('DELETE FROM fri_member_summary_calls')
    return claim(agent)


def edited(client, revision=0, **changes):
    """Member 20 changing their summary, from their DM unless told otherwise."""
    return client.post('/chat/memory/summary', headers=headers('fri'), json={
        **MINE, 'source': dm(1, '20'), 'revision': revision, 'action': 'replace', 'text': OWN, **changes})


def count(store, table):
    with store.connection() as db:
        return db.execute(f'SELECT count(*) FROM {table}').fetchone()[0]


def aged_out(store):
    with store.connection() as db:
        db.execute('DELETE FROM chat_turns')


def test_a_summary_is_built_only_from_what_everyone_could_read(world):
    client, store = world
    everyone, here = {'audience': 'server'}, {'audience': 'conversation'}
    settled(store, ('raid tonight', 'public:51', everyone), ('dm only', 'private:9', here),
            ('restricted', 'public:53', here), ('what build', 'public:52', everyone))
    offer = due(background(client))
    assert [(row['message'], row['conversation_id']) for row in offer['exchanges']] == [
        ('raid tonight', 'public:51'), ('what build', 'public:52')]


@pytest.mark.parametrize('deleted', [False, True], ids=['edited', 'deleted'])
def test_a_message_taken_back_after_its_exchange_aged_out_takes_the_summary(world, deleted):
    client, store = world
    taken, _ = summarized(client, store)
    aged_out(store)
    store.withdraw_saved('123', [taken], deleted=deleted)
    assert summary(store) is None


def test_a_message_taken_back_during_a_build_calls_the_build_off(world):
    client, store = world
    agent = background(client)
    taken, _ = settled(store, *((text, 'public:51', {'audience': 'server'}) for text in ('the '+MARKER, 'and more')))
    build = claimed(agent)
    aged_out(store)
    store.withdraw_saved('123', [taken])
    with pytest.raises(ValueError, match='expired'):
        finish(agent, *build, 'they said the '+MARKER)
    assert summary(store) is None


def test_a_message_withdrawn_after_newer_ones_pushed_it_out_takes_the_summary(world):
    client, store = world
    taken, _ = summarized(client, store)
    for age in range(60, 0, -10):
        readable(store, f'later chat {age}', age)
    assert withdraw(client, taken).json() == {'ok': True, 'removed': 0}
    assert summary(store) is None


def test_someone_turning_memory_off_takes_a_summary_and_a_reply_that_used_their_words(world):
    client, store = world
    agent = background(client)
    settled(store, ('about ash and raids', 'public:51', {'audience': 'server', 'provenance': [ASH]}),
            ('and more raids', 'public:51', {'audience': 'server'}))
    built(agent, 'ash plans raids with them')
    body = turn(source(age=1, channel='51'), 'hm', summary_generation=summary_generation_now(store))
    assert check(client, body).status_code == 200
    store.personal_control('30', 'disable')
    assert count(store, 'fri_member_summaries') == 0  # Gone with the change, not only hidden.
    assert check(client, body).status_code == post_turn(client, body).status_code == 409


def test_nothing_said_before_a_privacy_change_is_built_from_again(world):
    client, store = world
    summarized(client, store)
    save(store, 'I like chess', conversation='public:53', notes=[{'category': 'games', 'evidence': 'I like chess'}])
    [note] = entries(store, '123', 'public:53', '20')['entries']
    edit(store, '123', 'public:53', '20', note['id'], 0, source(channel='53'), 'remove')  # Leaves #51's exchanges.
    assert summary(store) is None and due(client.app.state.agent) is None


def test_a_message_sent_before_a_summary_edit_keeps_nothing_after_it(world):
    """Nor after another edit with the controller's clock three seconds back."""
    client, store = world
    summarized(client, store)
    early = [source(age=age, channel='51') for age in (2, 1)]
    for revision, (behind, said) in enumerate(zip((0, -3), early, strict=True)):
        with gene_clock(behind):
            assert edited(client, revision).status_code == 200
        saved = post_turn(client, turn(said, 'the '+MARKER, revision=revision+1))
        assert saved.json().get('kept') is False
    assert count(store, 'chat_turns') == 0


def test_a_summary_past_its_time_goes_unread_and_so_does_a_reply_written_from_it(world):
    client, store = world
    _, generation = summarized(client, store)
    body = turn(source(age=1, channel='51'), 'hm', summary_generation=generation)
    with store.connection() as db:
        db.execute('UPDATE fri_member_summaries SET refreshed=?', (time.time()-TTL-60,))
    store.prune_expired()
    assert count(store, 'fri_member_summaries') == 0
    assert check(client, body).status_code == 409


def test_a_summary_is_listed_and_changed_only_in_the_members_dm(world):
    client, store = world
    summarized(client, store)
    public = {**MINE, 'channel_id': '51', 'conversation_id': 'public:51'}
    listed = [written(client, '/chat/memory/notes', scope)['summary'] for scope in (MINE, public)]
    assert MARKER in listed[0]['text'] and listed[1] is None
    assert edited(client, **{**public, 'source': source(channel='51')}).status_code == 400
    assert edited(client, revision=5).status_code == 400  # From a panel opened before another change.
    assert MARKER in summary(store)


def test_a_members_own_words_survive_a_recheck_and_lead_the_next_build(world):
    client, store = world
    agent = client.app.state.agent
    summarized(client, store)
    assert edited(client).status_code == 200
    assert recheck(agent, fresh=True) == {'summaries': []} and summary(store) == OWN
    with store.connection() as db:  # Edited two hours ago, so what they said since has settled.
        db.execute('UPDATE fri_member_summaries SET through=through-7200')
        db.execute('UPDATE fri_member_summary_sources SET through=through-7200')
        revision = db.execute("SELECT revision FROM chat_revisions WHERE user_id='20'").fetchone()[0]
    for text in ('the raid went well', 'next raid friday'):
        said = turn(source(channel='51'), text, revision=revision, audience='server')
        assert post_turn(client, said).status_code == 200
    with store.connection() as db:
        db.execute('UPDATE chat_turns SET at=?', (time.time()-5400,))
    assert due(agent)['previous'] == {'text': OWN, 'origins': [], 'messages': []}


@pytest.mark.parametrize('kind', ['reminder', 'post'])
def test_a_delivery_whose_summary_is_being_checked_again_waits_and_is_sent_after(world, kind):
    client, store = world
    _, generation = summarized(client, store)
    now = time.time()
    if kind == 'reminder':
        item = written(client, '/social/reminders/prepare', reminder(dm(1), depending(generation)))['id']
        claiming, sending, table, waiting = '/social/reminders/claim', '/social/reminders/{}/sending', 'fri_reminders', 'scheduled'
    else:
        draft = written(client, '/workspace/save', work(dm(1), depending(generation)))['id']
        item, claiming, sending, table, waiting = 'p1', '/workspace/outbox/claim', '/workspace/posts/{}/sending', 'fri_posts', 'authorized'
    with store.connection() as db:
        if kind == 'reminder':
            db.execute("UPDATE fri_reminders SET state='scheduled',due=?", (now-60,))
        else:
            db.execute("INSERT INTO fri_posts(id,work_id,version,guild_id,user_id,dm_id,target_id,body,revision,state,"
                       "source,created,expires) VALUES ('p1',?,1,'123','30','19','51',?,0,'authorized','{}',?,?)",
                       (draft, SAID, now, now+300))

    send = lambda lease: client.post(sending.format(item), headers=headers('fri'), json={'lease': lease}).status_code  # noqa: E731
    first = written(client, claiming, {})
    asked = held_back(client)
    assert send(first['lease']) == 423 and rows(store, table)[item]['state'] == waiting
    answered(client, asked, 'ok')
    again = written(client, claiming, {})
    assert again['id'] == item and send(again['lease']) == 200


@pytest.mark.parametrize('again', [False, True], ids=['first change', 'changed before'])
def test_a_build_never_finished_leaves_nothing_of_a_member_who_cleared_their_chats(world, again):
    client, store = world
    with store.connection() as db:
        db.execute("INSERT INTO chat_revisions SELECT '20',0 WHERE ?", (again,))
    [taken, _] = settled(store, *((text, 'public:51', {'audience': 'server'}) for text in ('raid tonight', 'and more')))
    claimed(background(client))

    def kept():
        with store.connection() as db:
            return taken in str([tuple(row) for row in db.execute('SELECT value FROM agent_state')])
    assert kept()
    store.clear_chats('20')
    assert not kept()


def test_a_build_is_stopped_before_the_model_once_someone_it_reads_turns_memory_off(world):
    client, store = world
    agent = background(client)
    settled(store, ('about ash and raids', 'public:51', {'audience': 'server', 'provenance': [ASH]}),
            ('and more raids', 'public:51', {'audience': 'server'}))
    build, conversations, _ = claimed(agent)
    assert ready(agent, build, conversations, False)
    assert not ready(agent, build, [*conversations, 'public:53'], False)  # Not one it was offered.
    store.personal_control('30', 'disable')
    assert not ready(agent, build, conversations, False)


def resting(client, generation, user='20', message_id='800', first=1):
    """Another member's reply, draft and reminder, all resting on that member's summary."""
    repeated(client, generation, message_id=message_id, on=user, age=first)
    return (message_id, written(client, '/workspace/save', work(dm(first+1), depending(generation, user)))['id'],
            written(client, '/social/reminders/prepare', reminder(dm(first+2), depending(generation, user)))['id'])


def standing(store, items):
    reply, draft, note = items
    return [MARKER in words for words in (saved_reply(store, reply), rows(store, 'fri_work')[draft]['body'],
                                          rows(store, 'fri_reminders')[note]['body'])]


def test_what_rests_on_a_summary_outlives_its_rebuild_and_a_restart_but_not_a_withdrawal(world):
    client, store = world
    taken, generation = summarized(client, store)
    items = resting(client, generation)
    assert finish(client.app.state.agent, *rebuilding(client, store), 'they made new plans')['kept']
    assert standing(store, items) == [True]*3
    Store(store.path)
    assert standing(store, items) == [True]*3
    withdraw(client, taken)
    assert standing(store, items) == [False]*3


def test_a_restart_keeps_what_rests_on_a_current_summary(world):
    client, store = world
    _, generation = summarized(client, store)
    items = resting(client, generation)
    Store(store.path)
    assert standing(store, items) == [True]*3


def test_a_summary_going_takes_only_what_rests_on_it(world):
    client, store = world
    taken, generation = summarized(client, store)
    for age in (7300, 7250):
        readable(store, 'i main a healer', age, user='40', conversation='public:52')
    built(client.app.state.agent, 'they main a healer')
    gone = resting(client, generation)
    kept = resting(client, summary_generation_now(store, '40'), user='40', message_id='801', first=5)
    plain = turn(source(age=9, channel='51'), 'hi', reply='hey', reply_message_id='802')  # Member 20's own.
    assert post_turn(client, plain).status_code == 200
    public = written(client, '/workspace/save', {  # The member's own words, from their own message in the channel.
        **work(source(age=10, user='30', channel='51'), depending(generation)), 'channel_id': '51',
        'conversation_id': 'public:51', 'request_text': 'save '+SAID})
    withdraw(client, taken)
    assert standing(store, gone) == [False]*3 and standing(store, kept) == [True]*3
    assert saved_reply(store, '802') == 'hey' and rows(store, 'fri_work')[public['id']]['body'] == SAID
