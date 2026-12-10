"""A withdrawn message (deleted or edited) takes the web research receipt that came from it."""
import json

import pytest

from state.test_fri_endings import source
from state.test_fri_research import ASKED, RECEIPT, TOPIC, look_again, said


def research(store):
    return store.chat_context('123', 'public:1', '20')['web_research']


def asked(store, user='20', query=RECEIPT['query'], **extra):
    """A turn of `user`'s in public:1 that asked for research, saved with its receipt; its message ID."""
    said_by = extra.pop('source', None) or source(user=user, channel='1')
    store.save_chat('123', 'public:1', user, 0, extra.pop('text', 'fri lookup '+query), 'checked', 'model', 'high',
                    source=said_by, web_receipt={**RECEIPT, 'query': query}, provenance=[], **extra)
    return said_by['id']


def withdraw(store, message_id, user='20', deleted=False):
    store.withdraw_turn('123', 'public:1', user, message_id, deleted=deleted)


@pytest.mark.parametrize('deleted', [True, False])
def test_its_asking_message_withdrawn_takes_the_receipt(store, deleted):
    message = asked(store)
    assert research(store)
    withdraw(store, message, deleted=deleted)
    assert research(store) == []


def test_any_message_of_its_burst_takes_the_receipt(store):
    first, last = source(age=4, channel='1'), source(age=2, channel='1')
    burst = [{'source': first, 'text': 'hey fri'}, {'source': last, 'text': 'fri lookup Python release'}]
    asked(store, source=last, burst=burst)
    withdraw(store, first['id'])
    assert research(store) == []


def test_the_earlier_message_it_looked_again_at_takes_the_receipt(store):
    earlier = said(store)['id']
    current = look_again(store)
    asked(store, source=current, query=TOPIC, text='could you look that one up again')
    with store.connection() as db:
        assert json.loads(db.execute('SELECT sources FROM web_research').fetchone()[0]) == [current['id'], earlier]
    withdraw(store, earlier)
    assert research(store) == []


def test_the_earlier_message_withdrawn_before_the_save_takes_its_permit(store):
    earlier = said(store)['id']
    current = look_again(store)
    withdraw(store, earlier)
    with pytest.raises(ValueError, match='no matching public request'):
        asked(store, source=current, query=TOPIC, text='could you look that one up again')
    assert research(store) == []


def test_other_messages_and_members_leave_it(store):
    unrelated = said(store, text=ASKED)['id']
    mine, theirs = asked(store), asked(store, user='30')
    withdraw(store, unrelated)
    assert research(store)
    withdraw(store, mine)
    assert research(store) == []
    assert store.chat_context('123', 'public:1', '30')['web_research']  # Another member's, in the same channel.
    withdraw(store, theirs, user='30')
    assert store.chat_context('123', 'public:1', '30')['web_research'] == []


# Review round 1 of gene #297: each fails on db4fe8a.

def test_a_clarification_topic_withdrawn_in_flight_keeps_no_receipt(store):
    from fri.state.fri_research import start
    asking = source(age=30, channel='1')
    store.save_chat('123', 'public:1', '20', 0, 'fri look up the harbor race results', 'which year?', 'model', 'high',
                    source=asking, provenance=[], clarification={'goal': 'web', 'topic': 'the harbor race results',
                                                                 'question': 'which year?'})
    answer, query = source(channel='1'), 'the harbor race results; clarification: this year'
    start(store, '123', 'public:1', '20', 0, answer, 'this year', query)
    withdraw(store, asking['id'])
    with pytest.raises(ValueError, match='no matching public request'):
        asked(store, source=answer, query=query, text='this year')
    assert research(store) == []


