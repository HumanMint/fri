"""Each thread keeps one database connection, with the commits, rollbacks and clean end one per call had."""
import asyncio
import contextlib
import os
import sqlite3
import sys
import threading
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
        assert second.execute('PRAGMA synchronous').fetchone()[0] == 2  # FULL: on disk once committed.
    with ThreadPoolExecutor(1) as other:
        def elsewhere():
            with store.connection() as db:
                return db
        assert other.submit(elsewhere).result() is not first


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
        agent = SimpleNamespace(fri=SimpleNamespace(api=api, invalidate_controls_catalog=lambda: None),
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
        await loading
        return sdk.ready
    try:
        assert asyncio.run(go())
    finally:
        sys.modules.pop('anthropic', None)
