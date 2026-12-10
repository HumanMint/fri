"""SQLite floor triggers keep an older controller's rollback writes from lowering erasure/removal cutoffs (C-6)."""

import time

import pytest

from fri.state.fri_memory import TTL
from fri.state.fri_memory_store import erased, erased_on_discord, last_removal, record_erasure
from fri.state.fri_social_store import Social
from fri.state.store import Store
from state.test_fri_erasure_clock import (  # noqa: F401
    REAL,
    gene,
    gene_clock,
    remove_a_note,
)
from state.test_fri_social import DM, PUBLIC, task, task_rows


def replayed(path, offset):
    store = Store.__new__(Store)
    store.path = path
    with store.connection() as db:
        db.execute('BEGIN IMMEDIATE')
        db.execute('DELETE FROM personal_note_removals WHERE user_id=?', ('20',))
        db.execute('INSERT INTO personal_erasures VALUES (?,?) ON CONFLICT(user_id) DO UPDATE SET at=excluded.at',
                   ('20', REAL() + offset))


def cutoffs(path):
    store = Store.__new__(Store)
    store.path = path
    with store.connection() as db:
        return {'removed_at': last_removal(db, '123', '20'), 'removed_at_discord': last_removal(db, '123', '20', True),
                'erased_at': erased(db, '20') or 0, 'erased_at_discord': erased_on_discord(db, '20') or 0}


def path_of(gene):  # noqa: F811
    return gene.app.state.store.path


def test_an_older_genes_erasure_never_lowers_a_removals_cutoff(gene):  # noqa: F811
    removal = REAL()
    remove_a_note(gene, 2, removal)
    before = cutoffs(path_of(gene))
    assert before['removed_at'] >= removal + 1.9
    replayed(path_of(gene), -3)
    Store(path_of(gene))
    after = cutoffs(path_of(gene))
    assert all(after[key] >= before['removed_at'] for key in after), (before, after)
    with gene.app.state.store.connection() as db:
        assert db.execute('SELECT count(*) FROM personal_cutoff_floors').fetchone()[0] == 0


def test_an_older_genes_erasure_never_lowers_an_earlier_erasures_stamp(gene):  # noqa: F811
    path = path_of(gene)
    store = Store.__new__(Store)
    store.path = path
    with gene_clock(2), store.connection() as db:
        db.execute('BEGIN IMMEDIATE')
        record_erasure(db, '20', REAL() + 2, REAL())
    before = cutoffs(path)
    replayed(path, -3)
    Store(path)
    after = cutoffs(path)
    assert after['erased_at'] >= before['erased_at'] and after['erased_at_discord'] >= before['erased_at_discord']
    assert after['removed_at'] >= before['removed_at'], (before, after)


def test_an_erasure_stamp_an_older_gene_moved_back_before_this_release_is_put_back(gene):  # noqa: F811
    path = path_of(gene)
    store = Store.__new__(Store)
    store.path = path
    with store.connection() as db:
        db.execute('BEGIN IMMEDIATE')
        record_erasure(db, '20', REAL() + 2, REAL())
    before = cutoffs(path)
    with store.connection() as db:
        db.execute('DROP TRIGGER erasure_kept_when_moved_back')
    replayed(path, -3)
    assert cutoffs(path)['erased_at'] < before['erased_at']
    Store(path)
    after = cutoffs(path)
    assert after['erased_at'] >= before['erased_at'] and after['erased_at_discord'] >= before['erased_at_discord']


def test_a_removal_that_lapses_raises_no_erasure(gene):  # noqa: F811
    path = path_of(gene)
    store = Store.__new__(Store)
    store.path = path
    with store.connection() as db:
        db.execute('BEGIN IMMEDIATE')
        record_erasure(db, '20', REAL() - TTL - 7200)
        db.execute("INSERT INTO personal_note_removals VALUES ('123','server','20','x',?)", (REAL() - TTL - 3600,))
    with store.connection() as db:
        db.execute('DELETE FROM personal_note_removals WHERE at<?', (REAL() - TTL,))
    before = cutoffs(path)
    Store(path)
    assert cutoffs(path) == before


def test_this_genes_own_erasure_leaves_no_floor_behind(gene):  # noqa: F811
    remove_a_note(gene, 0)
    gene.app.state.store.personal_control('20', 'disable')
    with gene.app.state.store.connection() as db:
        assert db.execute('SELECT count(*) FROM personal_cutoff_floors').fetchone()[0] == 0


# Scheduled tasks: whatever ends a member's memory, or a message or channel one came from, ends the task and wipes its words.

def three(store):
    """The member's DM task, their task in #456, and another member's task in #456: by label."""
    social = Social(store)
    return {'dm': task(social, 1, scope=DM), 'public': task(social, 2, scope=PUBLIC),
            'theirs': task(social, 3, scope={**PUBLIC, 'user_id': '11'})}


def ended(store, rows):
    """Labels of the tasks gone or cancelled with their words wiped; the rest must be untouched."""
    now = task_rows(store)
    gone = {label for label, row in rows.items() if row['id'] not in now or (now[row['id']]['state'], now[row['id']]['body']) == ('cancelled', '')}
    assert all(now[row['id']]['state'] == 'scheduled' and now[row['id']]['body'] for label, row in rows.items() if label not in gone)
    return gone


# What an older controller writes: (statements, the tasks that end). {src} is the public task's message.
OLDER = {
    'memory off, new': (["INSERT INTO personal_preferences VALUES ('10',0)"], {'dm', 'public'}),
    'memory off, edited': (["INSERT INTO personal_preferences VALUES ('10',1)", "UPDATE personal_preferences SET enabled=0"], {'dm', 'public'}),
    'privacy revision': (["INSERT INTO chat_revisions VALUES ('10',1) ON CONFLICT(user_id) DO UPDATE SET revision=revision+1"], {'dm', 'public'}),
    'message withdrawn': (["INSERT INTO chat_turn_withdrawals VALUES ('123','10','{src}',{now})"], {'public'}),
    'message fenced': (["INSERT INTO chat_message_fences(guild_id,message_id,at,deleted) VALUES ('123','{src}',{now},1)"], {'public'}),
    'channel withdrawn': (["INSERT INTO chat_channel_withdrawals VALUES ('123','456',{now})"], {'public', 'theirs'}),
}


def older_writes(store, rows, name):
    statements, ends = OLDER[name]
    with store.connection() as db:
        for statement in statements:
            db.execute(statement.format(src=rows['public']['source_id'], now=time.time()))
    return ends


@pytest.mark.parametrize('name', OLDER)
def test_an_older_controllers_privacy_writes_end_tasks_at_once_through_triggers(store, name):
    rows = three(store)
    assert ended(store, rows) == set()
    expected = older_writes(store, rows, name)
    assert ended(store, rows) == expected


@pytest.mark.parametrize('name', OLDER)
def test_tasks_an_older_controller_ended_before_these_triggers_existed_end_at_the_next_start(store, name):
    rows = three(store)
    without_task_triggers(store)
    expected = older_writes(store, rows, name)
    assert ended(store, rows) == set()
    Store(store.path)
    assert ended(store, rows) == expected


def without_task_triggers(store):
    with store.connection() as db:
        for trigger in [row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='trigger' AND name LIKE 'fri_tasks_%'")]:
            db.execute(f'DROP TRIGGER {trigger}')


def test_erasing_or_switching_off_memory_deletes_the_members_tasks_and_no_one_elses(store):
    rows = three(store)
    without_task_triggers(store)  # This controller's own code does it, not the database.
    store.personal_control('10', 'disable')
    assert ended(store, rows) == {'dm', 'public'} and {row['user_id'] for row in task_rows(store).values()} == {'11'}
    other = task(Social(store), 4, scope={**DM, 'user_id': '12'})
    store.erase_user('12')
    assert other['id'] not in task_rows(store)


def test_withdrawing_a_message_cancels_its_tasks_even_once_its_exchange_was_trimmed(store):
    rows = three(store)
    without_task_triggers(store)
    store.withdraw_turn('123', 'private:999', '10', rows['dm']['source_id'])  # By conversation and member.
    assert ended(store, rows) == {'dm'}
    store.withdraw_saved('123', [rows['public']['source_id']])  # By message alone: no saved exchange names it.
    assert ended(store, rows) == {'dm', 'public'}
    with store.connection() as db:
        assert db.execute('SELECT count(*) FROM chat_turns').fetchone()[0] == 0
