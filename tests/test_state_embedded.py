import asyncio
import contextlib
import signal
import subprocess
import sys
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


RUNNER = '''
import asyncio, sys, os
from pathlib import Path
from types import SimpleNamespace
import aiohttp, discord
from fri import fri as runtime
import fri.fri_agent

marker = Path(sys.argv[1])
def record(text):
    with marker.open('a') as f:
        f.write(text + '\\n')
class Agent:  # Only what setup_hook and close touch; the controller is what is under test.
    def __init__(self, fri): pass
    async def start(self): record('agent started')
    def close(self): record('agent closed')
fri.fri_agent.Agent = Agent
runtime.sessions = lambda client: SimpleNamespace(close_all=lambda: asyncio.sleep(0))
class Runner(runtime.Fri):
    def __init__(self):
        discord.Client.__init__(self, intents=discord.Intents.none())
        self.url, self.token = 'http://unused', os.environ['GENE_FRI_TOKEN']
        self.guild_id = 1
        self.tree = runtime.FriTree(self)
        self.tree.sync = lambda **k: asyncio.sleep(0)  # No Discord here.
        self.watcher = SimpleNamespace(due=lambda: False)
        self.health = self.owner_reviews = SimpleNamespace(cancel=lambda: None, start=lambda: None)
        self.watching = self.sign_in_notice = self.agent = self.session = None
        self.jpcall_calls = self.jpcall_engine = self.jpcall_config = None
        self.capabilities = frozenset()
    def add_view(self, *a, **k): pass
    def add_dynamic_items(self, *a, **k): pass
    async def keep_watch(self): await asyncio.Event().wait()
    async def start(self, *args, **kwargs):
        await self.setup_hook()  # The real one: server, contract check, agent.
        record('contract ok: %s port %s' % (len(self.capabilities) > 0, self.embedded[0][2]))
        await asyncio.Event().wait()
runtime.Fri = Runner
runtime.main()
record('main returned')
'''


def run_entry_point(tmp_path, **env):
    marker = tmp_path / 'marker.txt'
    base = {'PATH': '/usr/bin:/bin', 'PYTHONDONTWRITEBYTECODE': '1', 'PYTHONPATH': str(Path(runtime.__file__).resolve().parents[1]),
            'FRI_DATA': str(tmp_path / 'data'), 'DISCORD_TOKEN': 'synthetic-unused', 'FRI_EMBED_CONTROLLER': '1',
            'GENE_DB': str(tmp_path / 'state.sqlite3'), 'GENE_GUILD_ID': '1', 'GENE_OWNER_ID': '2',
            'GENE_WORKSHOP_CHANNEL_ID': '3', 'GENE_RUNTIME_TOKEN': 'r' * 32, 'GENE_WORKER_TOKEN': 'w' * 32,
            'GENE_DEPLOY_TOKEN': 'd' * 32, 'GENE_FRI_TOKEN': 'f' * 32, **env}
    process = subprocess.Popen([sys.executable, '-B', '-c', RUNNER, str(marker)], env=base, stdout=subprocess.PIPE,
                               stderr=subprocess.PIPE, text=True)
    return process, marker


def test_the_real_entry_point_reaches_the_contract_check_and_shuts_down_in_order(tmp_path):
    process, marker = run_entry_point(tmp_path)
    try:
        deadline = time.monotonic() + 20
        while not (marker.exists() and 'contract ok' in marker.read_text()):
            if process.poll() is not None or time.monotonic() > deadline:
                pytest.fail(f'did not reach the contract check: {process.communicate(timeout=1)}')
            time.sleep(0.05)
        port = int(marker.read_text().split('port ')[1].split()[0])
        process.send_signal(signal.SIGTERM)
        out = process.communicate(timeout=15)
    finally:
        process.kill()
    assert process.returncode == 0, out
    assert marker.read_text().splitlines()[-2:] == ['agent closed', 'main returned']
    import socket
    with pytest.raises(OSError), socket.create_connection(('127.0.0.1', port), timeout=1):
        pass


def test_a_controller_that_will_not_configure_refuses_the_cold_start(tmp_path):
    process, marker = run_entry_point(tmp_path, GENE_FRI_TOKEN='short')
    out = process.communicate(timeout=20)
    assert process.returncode != 0 and 'Four distinct service tokens' in out[1], out
    assert 'contract ok' not in (marker.read_text() if marker.exists() else '')
