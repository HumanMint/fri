"""Structural saved-answer ancestry, including question-only history."""
import pytest

from fri.state.store import DRAWN, Store
from state.test_turn_withdrawal import save


def replies(store, user):
    return store.chat_context('123', 'public:51', user)['turns']


def test_second_and_third_hop_keep_question_only_turn(store):
    a = save(store, 'A', user='20', reply_message_id='901')
    save(store, 'B', user='30', drew_on=[a], reply_message_id='902')
    b = replies(store, '30')[0]
    assert b['answer_id'] == '902'
    save(store, 'C', user='40', carried_answers=['902'], reply_message_id='903')
    save(store, 'D', user='50', carried_answers=['903'], reply_message_id='904')
    save(store, 'question only', user='60', drew_on=[b['source']['id']], carried_answers=[])
    store.withdraw_saved('123', [a], deleted=True)
    store = Store(store.path)
    assert replies(store, '30')[0]['reply'] == DRAWN
    assert replies(store, '30')[0]['answer_id'] is None
    assert replies(store, '40')[0]['reply'] == DRAWN
    assert replies(store, '50')[0]['reply'] == DRAWN
    assert replies(store, '60')[0]['reply'] == 'okay'


@pytest.mark.parametrize('value', [None, '902', {}, [None], [True], ['bad'], list(map(str, range(1001)))])
def test_malformed_optional_fails_open(store, value):
    save(store, 'kept', carried_answers=value)
    store.withdraw_saved('123', ['999'], deleted=True)
    assert replies(store, '20')[0]['reply'] == 'okay'


def test_api_malformed_field_keeps_save(world):
    from state.test_api import headers
    from state.test_fri_endings import source
    client, store = world
    response = client.post('/chat/turn', headers=headers('fri'), json={
        'guild_id': '123', 'channel_id': '51', 'conversation_id': 'public:51', 'user_id': '20', 'revision': 0,
        'input': 'hello', 'reply': 'okay', 'model': 'model', 'effort': 'high',
        'source': source(channel='51'), 'provenance': [], 'carried_answers': 3})
    assert response.status_code == 200, response.text
    assert replies(store, '20')[0]['reply'] == 'okay'


def test_trimmed_middle_turn_preserves_answer_message_ancestry(store):
    a = save(store, 'A', user='20', reply_message_id='901')
    b = save(store, 'B', user='30', drew_on=[a], reply_message_id='902')
    save(store, 'C', user='30', carried_answers=['902'], reply_message_id='903')
    save(store, 'question only', user='40', drew_on=[b])
    for i in range(5):
        save(store, f'newer {i}', user='30')
    assert all(t['input'] != 'B' for t in replies(store, '30'))
    store = Store(store.path)
    store.withdraw_saved('123', [a], deleted=True)
    assert next(t for t in replies(store, '30') if t['input'] == 'C')['reply'] == DRAWN
    assert replies(store, '40')[0]['reply'] == 'okay'




def test_a_reply_an_older_version_retires_is_marked_at_once(store):
    """Plain SQL, as a version that knows no mark would write it."""
    save(store, 'A', user='20', reply_message_id='901')
    with store.connection() as db:
        assert db.execute('SELECT answer_retired FROM chat_turns').fetchone()[0] == 0
        db.execute('UPDATE chat_turns SET reply=?,verbatim=0', (DRAWN,))
        assert db.execute('SELECT answer_retired FROM chat_turns').fetchone()[0] == 1
