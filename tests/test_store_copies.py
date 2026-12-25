"""conftest.py's copied store is what the real start creates."""
import sqlite3

import pytest

from conftest import copying
from fri.state.store import Store


def dump(path):
    with sqlite3.connect(path) as db:
        return list(db.iterdump()), db.execute('PRAGMA journal_mode').fetchone(), path.stat().st_mode


def test_a_copied_store_is_what_the_real_start_creates(tmp_path, new_stores_are_copies):
    new_stores_are_copies(Store.__new__(Store), tmp_path / 'real.sqlite3')
    copied = Store(tmp_path / 'made' / 'copied.sqlite3')
    assert dump(copied.path) == dump(tmp_path / 'real.sqlite3')


def test_a_failed_first_start_is_not_copied(tmp_path_factory, tmp_path, new_stores_are_copies):
    starts = []

    def create(self, path):
        new_stores_are_copies(self, path)
        starts.append(path)
        if len(starts) == 1:
            raise sqlite3.OperationalError('stopped halfway')

    start = copying(create, lambda: tmp_path_factory.mktemp('store'))
    with pytest.raises(sqlite3.OperationalError, match='halfway'):
        start(Store.__new__(Store), tmp_path / 'first.sqlite3')
    assert not (tmp_path / 'first.sqlite3').exists()
    start(Store.__new__(Store), tmp_path / 'second.sqlite3')
    assert len(starts) == 2  # The second store ran the real start again.
