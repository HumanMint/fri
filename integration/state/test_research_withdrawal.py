"""A withdrawn message (deleted or edited) takes the web research receipt that came from it."""
import json
import sqlite3
import time

import pytest

from fri.state.store import Store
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


def test_a_legacy_receipt_stays_until_it_expires(store):
    message = asked(store)
    with store.connection() as db:  # As an older controller saves one: no sources.
        db.execute('UPDATE web_research SET sources=NULL')
    withdraw(store, message)
    assert research(store)
    with store.connection() as db:
        db.execute('UPDATE web_research SET created=?', (time.time()-86401,))
    store.status()
    assert research(store) == []


def test_the_column_is_added_to_an_old_database_and_an_older_controllers_insert_still_works(tmp_path):
    path = tmp_path/'old.sqlite3'
    with sqlite3.connect(path) as db:
        db.execute('CREATE TABLE web_research (id INTEGER PRIMARY KEY, '
                   'guild_id TEXT,user_id TEXT,channel_id TEXT,created REAL,receipt TEXT)')
        db.execute('INSERT INTO web_research(guild_id,user_id,channel_id,created,receipt) VALUES (?,?,?,?,?)',
                   ('123', '20', 'public:1', time.time(), json.dumps(RECEIPT)))
    store = Store(path)
    Store(path)  # Starting again leaves it as it is.
    with sqlite3.connect(path) as db:
        assert 'sources' in {row[1] for row in db.execute('PRAGMA table_info(web_research)')}
        db.execute('INSERT INTO web_research(guild_id,user_id,channel_id,created,receipt) VALUES (?,?,?,?,?)',
                   ('123', '20', 'public:1', time.time(), json.dumps({**RECEIPT, 'query': 'Python roadmap'})))
        assert [row[0] for row in db.execute('SELECT sources FROM web_research')] == [None, None]
        # Its permits too: it adds them by position, so that table keeps its columns.
        db.execute('INSERT INTO web_requests VALUES (?,?,?,?,?,?,?)', ('123', 'public:1', '20', '9001', 0, time.time(),
                                                                      RECEIPT['query']))
    assert [r['query'] for r in research(store)] == ['Python roadmap', RECEIPT['query']]


# Review round 1 of gene #297: each fails on db4fe8a.

def receipts(store):
    with store.connection() as db:
        return [json.loads(row[0]) for row in db.execute('SELECT sources FROM web_research ORDER BY id')]


def pre_pr(path):
    """A database as the controller before this change left it: no sources for receipts or permits."""
    Store(path)
    with sqlite3.connect(path) as db:
        db.execute('ALTER TABLE web_research DROP COLUMN sources')
        db.execute('DROP TABLE IF EXISTS web_request_sources')


def test_concurrent_first_starts_on_an_old_database_all_succeed(tmp_path):
    import shutil
    import threading
    pre_pr(tmp_path/'old.sqlite3')
    for attempt in range(8):
        path = tmp_path/f'race-{attempt}.sqlite3'
        shutil.copy(tmp_path/'old.sqlite3', path)
        barrier, errors = threading.Barrier(4), []
        def start():
            barrier.wait()
            try:
                Store(path)
            except Exception as error:  # noqa: BLE001 - any failure to start is the finding.
                errors.append(error)
        threads = [threading.Thread(target=start) for _ in range(4)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        assert errors == []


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


@pytest.mark.parametrize('deleted', [True, False])
def test_a_trimmed_turns_message_withdrawn_unplaced_takes_the_receipt(store, deleted):
    message = asked(store)
    with store.connection() as db:  # Trimmed since: newer exchanges pushed it out.
        db.execute('DELETE FROM chat_turns')
    store.withdraw_saved('123', [message], deleted=deleted)
    assert research(store) == []


def test_an_earlier_bursts_other_message_withdrawn_after_a_trim_takes_the_receipt(store):
    first, last = source(age=20, channel='1'), source(age=18, channel='1')
    burst = [{'source': first, 'text': 'hey fri'}, {'source': last, 'text': ASKED}]
    store.save_chat('123', 'public:1', '20', 0, ASKED, 'nothing verified yet', 'model', 'high', source=last,
                    burst=burst, provenance=[])
    current = look_again(store)
    asked(store, source=current, query=TOPIC, text='could you look that one up again')
    with store.connection() as db:
        db.execute('DELETE FROM chat_turns')
    store.withdraw_saved('123', [first['id']])
    assert research(store) == []


def test_a_later_message_sharing_the_topic_leaves_the_permit(store):
    said(store)
    current = look_again(store)
    later = said(store, text='btw '+TOPIC+' was fun')['id']  # Said while the research runs; not what it came from.
    withdraw(store, later)
    asked(store, source=current, query=TOPIC, text='could you look that one up again')
    assert [r['query'] for r in research(store)] == [TOPIC]


def test_settling_an_older_controllers_withdrawal_takes_the_receipt(store):
    message = asked(store)
    with store.connection() as db:  # As an older controller withdraws it: the exchange and a fence, no receipt.
        db.execute('DELETE FROM chat_turns')
        db.execute('INSERT INTO chat_turn_withdrawals VALUES (?,?,?,?)', ('123', '20', message, time.time()))
    restarted = Store(store.path)
    assert research(restarted) == []


def test_settling_an_older_controllers_deletion_of_a_trimmed_turn_takes_the_receipt(store):
    message = asked(store)
    with store.connection() as db:  # An older controller can't place it (trimmed), so it keeps only a deletion fence.
        db.execute('DELETE FROM chat_turns')
        db.execute('INSERT INTO chat_message_fences(guild_id,message_id,at,deleted) VALUES (?,?,?,1)',
                   ('123', message, time.time()))
    restarted = Store(store.path)
    assert research(restarted) == []


def test_a_receipts_sources_name_each_message_once(store):
    first, last = source(age=4, channel='1'), source(age=2, channel='1')
    burst = [{'source': first, 'text': 'hey fri'}, {'source': last, 'text': 'fri lookup Python release'}]
    asked(store, source=last, burst=burst)
    [sources] = receipts(store)
    assert sorted(sources) == sorted({first['id'], last['id']}) and len(sources) == 2
