import asyncio
import contextlib
import signal
import time
from pathlib import Path
from types import SimpleNamespace

import aiohttp
import pytest

from fri import fri as runtime
from fri.state import serve
from fri.state.api import create_app
from fri.state.config import Settings


@contextlib.asynccontextmanager
async def embedded(tmp_path):
    conf = Settings(Path(tmp_path / 'state.sqlite3'), 'guild', 'owner', 'runtime-' + 'x' * 32,
                    'worker-' + 'x' * 32, 'deploy-' + 'x' * 32, workshop_channel_id='workshop',
                    fri_token='fri-' + 'x' * 32)
    app = create_app(conf)
    server, task, port = await serve.start(app)
    try:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=20)) as session:
            yield SimpleNamespace(app=app, session=session, url=f'http://127.0.0.1:{port}', token=conf.fri_token)
    finally:
        await serve.stop(server, task)


def test_fri_api_reaches_its_own_controller(tmp_path):
    async def go():
        async with embedded(tmp_path) as fri:
            return await runtime.Fri.api(fri, 'GET', '/fri/contract')
    assert runtime.compatible(asyncio.run(go()))


def test_wrong_token_is_a_rejection(tmp_path):
    async def go():
        async with embedded(tmp_path) as fri:
            fri.token = 'nope'
            await runtime.Fri.api(fri, 'GET', '/fri/contract')
    with pytest.raises(runtime.ControllerRejected) as caught:
        asyncio.run(go())
    assert caught.value.status == 401


def test_signals_and_loop_survive_a_burst(tmp_path):
    before = {sig: signal.getsignal(sig) for sig in (signal.SIGINT, signal.SIGTERM)}

    async def go():
        ticks, stop = [], asyncio.Event()

        async def heartbeat():  # What the Discord gateway needs: the loop turning while handlers run.
            last = time.monotonic()
            while not stop.is_set():
                await asyncio.sleep(0.01)
                ticks.append(time.monotonic() - last)
                last = time.monotonic()
        async with embedded(tmp_path) as fri:
            beat = asyncio.create_task(heartbeat())
            await asyncio.gather(*(runtime.Fri.api(fri, 'GET', '/fri/contract') for _ in range(200)))
            stop.set()
            await beat
        return max(ticks)
    assert asyncio.run(go()) < 0.5
    assert {sig: signal.getsignal(sig) for sig in before} == before


def test_outside_listener_serves_only_reds_routes(tmp_path):
    async def go():
        async with embedded(tmp_path) as fri:
            app = fri.app
            outside, task, port = await serve.start(serve.Allowlist(app))
            try:
                async def status(method, path, token):
                    async with fri.session.request(method, f'http://127.0.0.1:{port}{path}',
                                                   headers={'Authorization': 'Bearer ' + token}) as r:
                        return r.status
                return [await status('GET', '/health', ''), await status('GET', '/status', fri.token),
                        await status('GET', '/fri/contract', fri.token), await status('POST', '/deploy/claim', 'x'),
                        await status('POST', '/runtime/controls/a%2Fb/start', 'x'), await status('GET', '/status/', fri.token)]
            finally:
                await serve.stop(outside, task)
    assert asyncio.run(go()) == [200, 200, 404, 404, 404, 404]


def test_a_taken_port_refuses_the_start_without_ending_the_process(tmp_path):
    async def go():
        async with embedded(tmp_path) as fri:
            port = int(fri.url.rsplit(':', 1)[1])
            with pytest.raises(OSError):
                await serve.start(fri.app, port=port)
            return await runtime.Fri.api(fri, 'GET', '/fri/contract')  # The first server is untouched.
    assert runtime.compatible(asyncio.run(go()))


def test_stop_returns_after_a_request_is_served_and_frees_the_port(tmp_path):
    async def go():
        async with embedded(tmp_path) as fri:
            port = int(fri.url.rsplit(':', 1)[1])
            await runtime.Fri.api(fri, 'GET', '/fri/contract')
        again, task, _ = await serve.start(fri.app, port=port)  # Only possible once the first one let go.
        await serve.stop(again, task)
        return [t for t in asyncio.all_tasks() if t is not asyncio.current_task()]
    assert asyncio.run(go()) == []


def test_the_loop_keeps_turning_while_a_write_waits_on_the_database_lock(tmp_path):
    import sqlite3

    async def go():
        async with embedded(tmp_path) as fri:
            lock = sqlite3.connect(tmp_path / 'state.sqlite3')
            lock.execute('BEGIN IMMEDIATE')  # Another writer holds the database.
            ticks = []

            async def beat():
                last = time.monotonic()
                while True:
                    await asyncio.sleep(0.01)
                    ticks.append(time.monotonic() - last)
                    last = time.monotonic()
            heartbeat = asyncio.create_task(beat())
            write = asyncio.create_task(runtime.Fri.api(fri, 'POST', '/privacy/erase', {'guild_id': 'guild', 'user_id': '20'}))
            await asyncio.sleep(1.5)
            held = not write.done()
            lock.rollback()
            heartbeat.cancel()
            write.cancel()
            return max(ticks), held
    lag, held = asyncio.run(go())
    assert held and lag < 0.25, (held, lag)  # `held`: the write really waited on the lock.
