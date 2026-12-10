"""SQLite floor triggers keep an older controller's rollback writes from lowering erasure/removal cutoffs (C-6)."""

from fri.state.fri_memory import TTL
from fri.state.fri_memory_store import erased, erased_on_discord, last_removal, record_erasure
from fri.state.store import Store
from state.test_fri_erasure_clock import (  # noqa: F401
    REAL,
    gene,
    gene_clock,
    remove_a_note,
)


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
