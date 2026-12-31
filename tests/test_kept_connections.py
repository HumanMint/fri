"""Each thread keeps one database connection, with the commits, rollbacks and clean end one per call had."""
import asyncio
import contextlib
import os
import sqlite3
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest

from fri.state.embed import Controller, local_client
from fri.state.store import Store

TOKENS = {'GENE_RUNTIME_TOKEN': 'r' * 32, 'GENE_FRI_TOKEN': 'f' * 32}
FRI = {'Authorization': 'Bearer ' + TOKENS['GENE_FRI_TOKEN']}


def environment(tmp_path):
    return {'GENE_DB': str(tmp_path / 'state' / 'state.sqlite3'), 'FRI_DATA': str(tmp_path / 'data'),
            'GENE_GUILD_ID': '1', 'GENE_OWNER_ID': '2', 'GENE_WORKSHOP_CHANNEL_ID': '3',
            'FRI_CONTROLLER_LISTEN': '127.0.0.1:0', **TOKENS}


def handles(path):
    """This process's open files on the database, its journal included."""
    found = []
    for entry in os.listdir('/proc/self/fd'):
        with contextlib.suppress(OSError):
            found.append(os.readlink(f'/proc/self/fd/{entry}'))
    return [name for name in found if name.startswith(str(path))]


needs_proc = pytest.mark.skipif(not os.path.isdir('/proc/self/fd'), reason='reads open files from /proc')


@pytest.fixture
def store(tmp_path):
    made = Store(tmp_path / 'state.sqlite3')
    with made.connection() as db:
        db.execute('CREATE TABLE kept_test (n INTEGER)')
    yield made
    made.close()


def rows(path):
    with contextlib.closing(sqlite3.connect(path)) as db:
        return [n for n, in db.execute('SELECT n FROM kept_test ORDER BY n')]


def checkpoint(path):
    """(busy, log, checkpointed) from outside: busy or a shortfall means someone still reads or writes."""
    with contextlib.closing(sqlite3.connect(path, timeout=0)) as db:
        return db.execute('PRAGMA wal_checkpoint(TRUNCATE)').fetchone()


def test_a_thread_keeps_its_connection_and_each_block_commits(store):
    with store.connection() as first:
        first.execute('INSERT INTO kept_test VALUES (1)')
    assert rows(store.path) == [1]
    with store.connection() as second:
        assert second is first and second.execute('PRAGMA foreign_keys').fetchone()[0] == 1
        assert second.execute('PRAGMA synchronous').fetchone()[0] == 1  # NORMAL, as before: the checkpoint syncs.
    with ThreadPoolExecutor(1) as other:
        def elsewhere():
            with store.connection() as db:
                return db
        assert other.submit(elsewhere).result() is not first


WORD = b'zanzibarquokka'  # In no other row.
DELETIONS = {
    'single': lambda store: store.withdraw_saved('1', [message(0)], deleted=True),
    'bulk': lambda store: store.withdraw_saved('1', [message(n) for n in range(6)], deleted=True),
    'edit': lambda store: store.withdraw_saved('1', [message(0)]),
    'clear': lambda store: store.clear_chats('5'),
    'forget me': lambda store: store.erase_user('5'),
}


class OnePerCall(Store):
    """The connection of `main` before this change: opened and closed for each block."""
    @contextlib.contextmanager
    def connection(self):
        db = sqlite3.connect(self.path, timeout=30)
        db.row_factory = sqlite3.Row
        db.execute('PRAGMA foreign_keys=ON')
        db.execute('PRAGMA synchronous=NORMAL')
        try:
            with db:
                yield db
        finally:
            db.close()


def message(n):
    return str(((int(time.time()) - 600 - 1420070400) * 1000 << 22) // 10**12 * 10**12 + n)


def holding(store):
    """The database's files (itself, -wal, -shm, a journal) that hold the word."""
    return {file.name.removeprefix(store.path.name) for file in store.path.parent.glob(store.path.name + '*') if WORD in file.read_bytes()}


def written(kind, folder):
    """A store with the word in six saved exchanges of member 5, their notes and search index. IDs and clock fixed."""
    folder.mkdir()
    made = kind(folder / 'state.sqlite3')
    for n in range(6):
        said = f'{WORD.decode()} number {n}'
        made.save_chat('1', 'public:3', '5', 0, said, f'you said {said}', 'model', 'high', provenance=[],
                       source={'kind': 'discord_message', 'id': message(n), 'user_id': '5', 'channel_id': '3', 'guild_id': '1', 'display_name': 'm'})
    with made.connection() as db:
        assert db.execute('SELECT count(*) FROM chat_turns WHERE input LIKE ?', (f'%{WORD.decode()}%',)).fetchone()[0] == 6
    return made


@pytest.mark.parametrize('how', DELETIONS)
def test_erased_words_are_in_no_file_they_would_not_be_in_with_a_connection_per_call(tmp_path, how):
    left = {}
    for kind in (OnePerCall, Store):
        store = written(kind, tmp_path / kind.__name__)
        assert holding(store) == {''}  # Saved: in the database alone.
        DELETIONS[how](store)
        left[kind] = holding(store)
        store.close()
    # The database itself may keep freed text (`PRAGMA secure_delete` is off here), on both alike.
    assert left[Store] <= left[OnePerCall] <= {''}


@pytest.mark.parametrize('how', DELETIONS)
@pytest.mark.parametrize('reader', ['thread', 'process'])
def test_a_slow_reader_delays_no_call_and_the_words_leave_once_it_ends(tmp_path, how, reader):
    store = written(Store, tmp_path / 'state')
    reading, go = threading.Event(), threading.Event()

    def read():
        with store.connection() if reader == 'thread' else contextlib.closing(sqlite3.connect(store.path)) as db:
            db.execute('BEGIN')
            db.execute('SELECT count(*) FROM chat_turns').fetchone()
            reading.set()
            go.wait(20)
    with ThreadPoolExecutor(1) as pool:
        running = pool.submit(read)
        assert reading.wait(10)
        began = time.monotonic()
        DELETIONS[how](store)
        with store.connection() as db:
            db.execute("UPDATE settings SET value='x' WHERE key='models_error'")
            assert db.execute('PRAGMA busy_timeout').fetchone()[0] == 30000  # Still what a write waits for another one.
        assert time.monotonic() - began < 5 and '-wal' in {f.name.removeprefix(store.path.name) for f in store.path.parent.iterdir() if f.stat().st_size}
        go.set()
        running.result()
    if reader == 'process':  # Nothing here noticed it end: the next call does, a read included.
        with store.connection() as db:
            db.execute('SELECT 1').fetchone()
    assert (store.path.parent / (store.path.name + '-wal')).stat().st_size == 0
    assert holding(store) <= {''}
    store.close()


def test_a_failed_checkpoint_is_not_the_calls_failure_and_is_tried_again(store, monkeypatch):
    def broken(self, script):
        raise sqlite3.OperationalError('synthetic')
    journal = store.path.parent / (store.path.name + '-wal')
    with contextlib.closing(sqlite3.connect(store.path)) as other:  # So a close doesn't empty it.
        other.execute('SELECT 1 FROM kept_test').fetchall()
        with monkeypatch.context() as patch:
            patch.setattr('fri.state.store.Kept.executescript', broken, raising=False)
            with store.connection() as db:
                db.execute('INSERT INTO kept_test VALUES (1)')
        assert journal.stat().st_size and rows(store.path) == [1]
        with store.connection() as again:
            assert again.execute('SELECT count(*) FROM kept_test').fetchone()[0] == 1
        assert again is not db and journal.stat().st_size == 0


def test_a_block_starts_only_once_a_running_checkpoint_is_over(store, monkeypatch):
    """One that had read and then wrote beside it would be refused at once: SQLite doesn't wait there."""
    folding, go, started, order = threading.Event(), threading.Event(), threading.Event(), []
    real = Store._empty_wal

    def slow(self, db):
        if not folding.is_set():
            folding.set()
            go.wait(10)
            order.append('emptied')
        real(self, db)

    def write():
        with store.connection() as db:
            db.execute('INSERT INTO kept_test VALUES (1)')

    def later():
        started.set()
        with store.connection() as db:
            order.append('began')
            db.execute('SELECT count(*) FROM kept_test').fetchone()
            db.execute('INSERT INTO kept_test VALUES (2)')
    with ThreadPoolExecutor(2) as pool:
        monkeypatch.setattr(Store, '_empty_wal', slow)
        first = pool.submit(write)
        assert folding.wait(10)
        second = pool.submit(later)
        assert started.wait(10)
        time.sleep(0.2)  # Time enough to begin, if nothing held it.
        go.set()
        first.result(), second.result()
    assert order == ['emptied', 'began'] and rows(store.path) == [1, 2]


def test_a_block_inside_a_write_neither_commits_nor_rolls_back_the_outer_one(store):
    with pytest.raises(KeyError):
        with store.connection() as outer:
            outer.execute('INSERT INTO kept_test VALUES (1)')
            with store.connection() as inner:
                assert inner.execute('SELECT count(*) FROM kept_test').fetchone()[0] == 0  # Not committed yet.
            assert outer.in_transaction and rows(store.path) == []
            raise KeyError
    assert rows(store.path) == []  # The outer rollback still takes it all.
    with store.connection() as outer:
        outer.execute('INSERT INTO kept_test VALUES (2)')
        with pytest.raises(KeyError):
            with store.connection() as inner:
                inner.execute('SELECT 1')
                raise KeyError
        assert outer.in_transaction
    assert rows(store.path) == [2]


@pytest.mark.parametrize('error', [None, KeyError, sqlite3.OperationalError])
def test_nothing_stays_open_between_calls(store, error):
    with store.connection() as db:
        db.executemany('INSERT INTO kept_test VALUES (?)', [(n,) for n in range(500)])
    held = []
    with pytest.raises(error) if error else contextlib.nullcontext():
        with store.connection() as db:
            held.append(db.execute('SELECT a.n FROM kept_test a, kept_test b'))
            held[0].fetchone()  # Half read, and still referred to, as a traceback would.
            if error:
                db.execute('INSERT INTO kept_test VALUES (999)')
                raise error('synthetic')
    with contextlib.closing(sqlite3.connect(store.path, timeout=0)) as other:
        other.execute('INSERT INTO kept_test VALUES (1000)')  # No write lock left,
        other.commit()
    assert checkpoint(store.path)[0] == 0  # and no read position.
    with store.connection() as db:
        assert db.execute('SELECT max(n), count(*) FROM kept_test').fetchone()[:] == (1000, 501)


@needs_proc
def test_a_finished_threads_connection_is_closed(store):
    store.close()
    fresh = Store(store.path)
    assert not handles(store.path)

    def read():
        with fresh.connection() as db:
            db.execute('SELECT 1').fetchone()
        seen.append(len(handles(store.path)))
    seen = []
    thread = threading.Thread(target=read)
    thread.start()
    thread.join()
    assert seen[0] and not handles(store.path)


@needs_proc
def test_close_from_another_thread_waits_for_a_call_still_running(store):
    inside, go = threading.Event(), threading.Event()

    def write():
        with store.connection() as db:
            db.execute('INSERT INTO kept_test VALUES (1)')
            inside.set()
            go.wait(10)
            db.execute('INSERT INTO kept_test VALUES (2)')
    with ThreadPoolExecutor(1) as pool:
        running = pool.submit(write)
        assert inside.wait(10)
        store.close()
        go.set()
        running.result()
        assert not handles(store.path)  # Though its thread lives on.
        with store.connection() as db:  # A late call still works, and keeps nothing.
            assert db.execute('SELECT count(*) FROM kept_test').fetchone()[0] == 2
        assert not handles(store.path)


def test_a_swapped_database_is_followed(store, tmp_path):
    with store.connection() as db:
        db.execute('INSERT INTO kept_test VALUES (1)')
    for name in ('path', 'restored'):
        with contextlib.closing(sqlite3.connect(tmp_path / name)) as db, db:
            db.execute('CREATE TABLE kept_test (n INTEGER)')
            db.execute('INSERT INTO kept_test VALUES (?)', (len(name),))
    first = store.path
    store.path = tmp_path / 'path'
    with store.connection() as db:
        assert db.execute('SELECT n FROM kept_test').fetchone()[0] == 4
    (tmp_path / 'restored').rename(store.path)  # Another file under the same name.
    with store.connection() as db:
        assert db.execute('SELECT n FROM kept_test').fetchone()[0] == 8
    store.path = first
    with store.connection() as db:
        assert db.execute('SELECT n FROM kept_test').fetchone()[0] == 1


def test_many_threads_at_once(store):
    def work(n):
        with store.connection() as db:
            db.execute('BEGIN IMMEDIATE')
            db.execute('INSERT INTO kept_test VALUES (?)', (n,))
        if n % 5 == 0:
            with pytest.raises(KeyError), store.connection() as db:
                db.execute('INSERT INTO kept_test VALUES (-1)')
                raise KeyError
    with ThreadPoolExecutor(20) as pool:
        list(pool.map(work, range(400)))
    assert rows(store.path) == list(range(400))


@needs_proc
@pytest.mark.parametrize('how', ['controller', 'local_client'])
def test_nothing_is_open_on_the_database_after_stop(tmp_path, how):
    async def go():
        env = environment(tmp_path)
        if how == 'controller':
            controller = await Controller.start(env)
            client, end = controller.client, controller.stop
        else:
            client = await local_client(FRI, env=env).__aenter__()
            end = client.aclose
        answers = await asyncio.gather(*(client.get('/agent/state', headers=FRI) for _ in range(30)))
        assert {answer.status_code for answer in answers} == {200} and handles(env['GENE_DB'])
        await end()
        return handles(env['GENE_DB'])  # The worker threads that served them are still alive.
    assert asyncio.run(go()) == []


@pytest.mark.parametrize('provider, loads', [('claude', True), ('chatgpt', False)])
def test_a_start_on_claude_loads_its_sdk_without_waiting_or_failing(monkeypatch, provider, loads):
    from fri import fri_agent
    asked, release = [], threading.Event()

    def slow(name):
        asked.append(name)
        release.wait(10)
        raise ImportError('synthetic')
    monkeypatch.setattr(fri_agent.importlib, 'import_module', slow)

    async def go():
        problems = []
        asyncio.get_running_loop().set_exception_handler(lambda _, context: problems.append(context))

        async def api(*_):
            return {'model_provider': provider}
        controller = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace()))
        agent = SimpleNamespace(fri=SimpleNamespace(api=api, invalidate_controls_catalog=lambda: None, controller=controller),
                                saved_turns=SimpleNamespace(retry=lambda: None),
                                heartbeat=SimpleNamespace(start=lambda: None))
        await asyncio.wait_for(fri_agent.Agent.start(agent), 5)  # The import is still running.
        release.set()
        await asyncio.get_running_loop().shutdown_default_executor()
        await asyncio.sleep(0)
        return problems
    assert asyncio.run(go()) == [] and asked == (['anthropic'] if loads else [])


def test_a_reply_waits_for_an_sdk_still_loading(monkeypatch, tmp_path):
    from fri import fri_chat
    (tmp_path / 'anthropic.py').write_text('import time\ntime.sleep(0.5)\nready = True\n')
    monkeypatch.syspath_prepend(str(tmp_path))
    monkeypatch.delitem(sys.modules, 'anthropic', raising=False)
    monkeypatch.setattr(fri_chat, 'claude_key', lambda: 'synthetic')

    async def go():
        loading = asyncio.create_task(asyncio.to_thread(fri_chat.importlib.import_module, 'anthropic'))
        while 'anthropic' not in sys.modules:
            await asyncio.sleep(0.01)
        sdk, _ = await fri_chat.claude_sdk(SimpleNamespace(latched=lambda: None))
        ready = getattr(sdk, 'ready', False)  # As it came back, before the first import is waited for.
        await loading
        return ready
    try:
        assert asyncio.run(go())
    finally:
        sys.modules.pop('anthropic', None)
