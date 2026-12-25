"""conftest.py's copied store is what the real start creates."""
import sqlite3

from fri.state.store import Store


def dump(path):
    with sqlite3.connect(path) as db:
        return list(db.iterdump()), db.execute('PRAGMA journal_mode').fetchone(), path.stat().st_mode


def test_a_copied_store_is_what_the_real_start_creates(tmp_path, new_stores_are_copies):
    new_stores_are_copies(Store.__new__(Store), tmp_path / 'real.sqlite3')
    copied = Store(tmp_path / 'made' / 'copied.sqlite3')
    assert dump(copied.path) == dump(tmp_path / 'real.sqlite3')
