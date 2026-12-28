"""Where a saved note, research or a request may show, and what goes when someone it quotes or its member takes it back.
Ported from Gene's controller tests, as test_summary_guards.py is."""

import time

import pytest

from fri.state.fri_memory_store import edit, entries
from state.test_fri_endings import source
from state.test_fri_mention_api import h as h
from state.test_fri_mention_api import invited, post
from state.test_fri_mention_api import source as mention_source
from state.test_fri_mention_api import turn as mention_turn
from state.test_turn_withdrawal import post_turn, turn

ASH = {'user_id': '30', 'revision': 0}
RECEIPT = {'query': 'raid release notes', 'answer': 'A new update.', 'sources': ['https://example.org/raids'],
           'checked_at': '2026-10-25T00:00:00+00:00'}


def say(store, text, *, conversation='public:51', category='games', revision=0, provenance=(), **extra):
    said = extra.pop('source', None) or source(channel=conversation.split(':')[1])
    return store.save_chat('123', conversation, '20', revision, text, 'noted', 'model', 'high', source=said,
                           notes=[{'category': category, 'evidence': text}], provenance=provenance, **extra)


def noted(store, conversation='private:9'):
    return [note['evidence'] for note in store.chat_context('123', conversation, '20')['personal_memory']['notes']]


def press(store, action):
    """The member's button on their only note in My memory: their revision after."""
    listed = entries(store, '123', 'private:9', '20')
    [note] = listed['entries']
    return edit(store, '123', 'private:9', '20', note['id'], listed['revision'], source(channel='9', guild=None),
                action)['revision']


def rows(store, table):
    with store.connection() as db:
        return [dict(row) for row in db.execute(f'SELECT * FROM {table}')]


@pytest.mark.parametrize('conversation,provenance', [('private:9', []), ('public:51', None)], ids=['a DM', 'unnamed words'])
def test_a_dm_or_words_of_unnamed_people_never_become_a_note_every_channel_sees(world, conversation, provenance):
    client, store = world
    channel = conversation.split(':')[1]
    body = turn(source(channel=channel, guild=None if channel == '9' else '123'), 'I like chess',
                conversation_id=conversation, channel_id='50' if channel == '9' else channel, provenance=provenance,
                audience='server', notes=[{'category': 'games', 'evidence': 'I like chess'}])
    if provenance is None:
        del body['provenance']
    assert post_turn(client, {**body, 'audience': 'conversation'}).status_code == 200  # Kept where it was said, it's fine.
    assert post_turn(client, body).status_code in (400, 422)
    assert noted(store, 'public:52') == []


@pytest.mark.parametrize('provenance', [None, [ASH]], ids=['unknown', 'ash'])
def test_a_private_note_that_may_quote_someone_cant_be_shared(store, provenance):
    say(store, 'I like chess', conversation='private:9', provenance=provenance)
    with pytest.raises(ValueError, match='someone else'):
        press(store, 'share')
    assert noted(store, 'public:52') == [] and noted(store) == ['I like chess']


def test_a_note_moved_to_a_dm_still_goes_with_whom_it_quoted(store):
    say(store, 'I like chess', provenance=[ASH], audience='server')
    press(store, 'keep')
    assert noted(store) == ['I like chess'] and noted(store, 'public:52') == []
    store.erase_user('30')
    assert noted(store) == []


def test_the_same_words_quoting_someone_and_not_stay_two_notes(store):
    say(store, 'I play chess')
    say(store, 'i play chess', provenance=[ASH])
    store.erase_user('30')
    assert noted(store, 'public:51') == ['I play chess']


def test_a_question_fri_left_open_goes_with_whom_it_quoted(store):
    question = {'goal': 'web', 'question': 'before or after ash moves?', 'topic': 'when are raids'}
    store.save_chat('123', 'public:51', '20', 0, 'when are raids', question['question'], 'model', 'high',
                    source=source(channel='51'), clarification=question, provenance=[ASH])
    assert store.chat_context('123', 'public:51', '20')['pending']['question'] == question['question']
    store.personal_control('30', 'disable')
    assert store.chat_context('123', 'public:51', '20')['pending'] is None and rows(store, 'chat_pending') == []


@pytest.mark.parametrize('taken_back', ['forgotten', 'a note removed'])
def test_a_ping_sent_before_words_were_taken_back_keeps_nothing_after(h, taken_back):  # noqa: F811
    if taken_back == 'forgotten':
        early = mention_source()
        assert post(h, '/privacy/erase', {'guild_id': '123', 'user_id': '20'}, role='runtime').status_code == 200
        h.store.personal_control('20', 'enable')
    else:
        early = mention_source(age=3)
        say(h.store, 'I like raids', audience='server')
        press(h.store, 'remove')
    _, scope, _ = invited(h, source=early, content='<@99> raid release notes')
    asked = {'revision': h.store.chat_context('123', 'public:51', '20')['revision'], 'input': 'raid release notes'}
    if taken_back == 'forgotten':
        assert post(h, '/chat/research/start', {**scope, **asked, 'query': RECEIPT['query']}).status_code == 400
    for _ in range(2):  # A retry answers the same.
        assert post(h, '/chat/turn', mention_turn(scope, **asked, web_receipt=RECEIPT)).json().get('kept') is False
    assert [rows(h.store, table) for table in ('chat_turns', 'web_research', 'web_requests')] == [[]]*3


@pytest.mark.parametrize('audience,left', [('server', set()), ('conversation', {'public:52'})])
def test_removing_a_note_takes_the_research_from_where_it_showed(store, audience, left):
    say(store, 'I like chess', audience=audience)
    with store.connection() as db:
        for place in ('public:51', 'public:52'):
            db.execute('INSERT INTO web_research(guild_id,user_id,channel_id,created,receipt) VALUES (?,?,?,?,?)',
                       ('123', '20', place, time.time(), '{"query": "I like chess. What else?"}'))
            db.execute('INSERT INTO web_requests VALUES (?,?,?,?,?,?,?)', ('123', place, '20', '1', 0, time.time(), 'chess'))
    press(store, 'remove')
    assert [{row['channel_id'] for row in rows(store, table)} for table in ('web_research', 'web_requests')] == [left]*2


def test_a_split_message_started_before_a_removal_brings_nothing_back(store):
    say(store, 'I like chess', audience='server')
    early, late = source(age=3, channel='51'), source(age=-1, channel='51')  # The rest comes after it.
    revision = press(store, 'remove')
    saved = store.save_chat('123', 'public:51', '20', revision, 'anyway', 'ok', 'model', 'high', source=late,
                            burst=[{'source': early, 'text': 'I like chess'}, {'source': late, 'text': 'anyway'}],
                            provenance=[], audience='server')
    assert saved.get('kept') is False and rows(store, 'chat_turns') == [] and noted(store, 'public:51') == []


def requested(store, source_id, *provenance):
    return store.request('123', '20', source_id, '', 'Add a raid checklist\nwith more detail', *provenance)['id']


def listed(store, conversation='private:9'):
    return {row['id']: row.get('title') for row in store.chat_context('123', conversation, '20')['requests']}


def test_an_erased_members_requests_are_nobodys(store):
    requested(store, 'one', [])
    store.erase_user('20')
    store.personal_control('20', 'enable')
    assert listed(store) == {} and [row['user_id'] for row in rows(store, 'jobs')] == ['deleted']


def test_requests_show_while_open_or_a_week_and_never_with_memory_off(store):
    still_open, settled = requested(store, 'one', []), requested(store, 'two', [])
    for days, shown in ((8, {still_open}), (1, {still_open, settled})):
        with store.connection() as db:
            db.execute("UPDATE jobs SET state='rejected',updated=? WHERE id=?", (time.time()-days*86400, settled))
        assert set(listed(store)) == shown
    store.personal_control('20', 'disable')
    assert listed(store) == {}


def test_a_request_shows_its_title_only_in_the_members_dm_and_only_in_their_own_words(store):
    own, quoting, unknown = requested(store, 'one', []), requested(store, 'two', [ASH]), requested(store, 'three')
    assert listed(store) == {own: 'Add a raid checklist', quoting: None, unknown: None}
    assert set(listed(store, 'public:51').values()) == {None}
