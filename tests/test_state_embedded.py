"""The lifted controller inside the Fri process: Fri.api calls it in process, and one real listener serves Red."""
import asyncio
import contextlib
import json
import signal
import socket
import sqlite3
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import aiohttp
import pytest

from fri import fri as runtime
from fri.state import serve
from fri.state.embed import Controller, local_client, settings_from_env

TOKENS = {'GENE_RUNTIME_TOKEN': 'r' * 32, 'GENE_FRI_TOKEN': 'f' * 32}
GOLDEN = Path(__file__).parent / 'golden' / 'red_request_schemas.json'


def environment(tmp_path, **more):
    return {'GENE_DB': str(tmp_path / 'state' / 'state.sqlite3'), 'FRI_DATA': str(tmp_path / 'data'),
            'GENE_GUILD_ID': 'guild', 'GENE_OWNER_ID': 'owner', 'GENE_WORKSHOP_CHANNEL_ID': 'workshop',
            'FRI_CONTROLLER_LISTEN': '127.0.0.1:0', **TOKENS, **more}


class Caller(SimpleNamespace):
    """What Fri.api needs of a Fri: its controller and token."""
    api = runtime.Fri.api


@contextlib.asynccontextmanager
async def embedded(tmp_path, **more):
    controller = await Controller.start(environment(tmp_path, **more))
    try:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=20)) as session:
            yield Caller(controller=controller, session=session, token=TOKENS['GENE_FRI_TOKEN'],
                         outside=f'http://127.0.0.1:{controller.outside_port}')
    finally:
        await controller.stop()


def test_fri_api_reaches_its_own_controller(tmp_path):
    async def go():
        async with embedded(tmp_path) as fri:
            return await fri.api('GET', '/agent/state')
    assert 'config' in asyncio.run(go())


def test_a_stalled_controller_handler_is_unreachable_not_a_hang(tmp_path):
    async def go():
        async with embedded(tmp_path) as fri:
            async def stalled(scope, receive, send):
                await asyncio.sleep(30)
            fri.controller.client._transport.app, fri.controller.client._transport.timeout = stalled, 0.1
            await fri.api('GET', '/agent/state')
    with pytest.raises(runtime.ControllerUnavailable):
        asyncio.run(go())


def test_wrong_token_is_a_rejection(tmp_path):
    async def go():
        async with embedded(tmp_path) as fri:
            fri.token = 'nope'
            await fri.api('GET', '/agent/state')
    with pytest.raises(runtime.ControllerRejected) as caught:
        asyncio.run(go())
    assert caught.value.status == 401


def test_the_loop_keeps_turning_through_a_burst(tmp_path):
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
            await asyncio.gather(*(fri.api('GET', '/agent/state') for _ in range(200)))
            stop.set()
            await beat
        return max(ticks)
    gap = asyncio.run(go())
    print(f'embedded burst max heartbeat gap: {gap:.6f} s')
    assert gap < 0.5


def test_stopping_the_controller_frees_a_parked_poll_at_once(tmp_path):
    async def go():
        controller = await Controller.start(environment(tmp_path))
        poll = asyncio.create_task(controller.client.post('/runtime/controls/poll', json={'actions': ['play']},
                                                          headers={'Authorization': 'Bearer ' + TOKENS['GENE_RUNTIME_TOKEN']}))
        await asyncio.sleep(0.3)
        assert not poll.done()  # Long-polling: it waits for work.
        began = time.perf_counter()
        await controller.stop()
        return poll, time.perf_counter()-began
    poll, took = asyncio.run(go())
    assert took < 2 and poll.done()  # Not the eight seconds the poll would have waited.
    assert poll.result().status_code == 200 and poll.result().json() is None


def test_outside_listener_serves_only_reds_routes(tmp_path):
    async def go():
        async with embedded(tmp_path) as fri:
            async def status(method, path, token):
                async with fri.session.request(method, fri.outside + path, headers={'Authorization': 'Bearer ' + token}) as r:
                    return r.status
            red = fri.controller.settings.runtime_token
            reached = [await status('GET', '/health', ''), await status('GET', '/status', red),
                       await status('POST', '/privacy/erase', red), await status('POST', '/runtime/health', red),
                       await status('POST', '/runtime/controls/poll', red),
                       await status('POST', '/runtime/controls/a/start', red),
                       await status('POST', '/runtime/controls/a/finish', red)]
            hidden = [await status('GET', '/agent/state', fri.token), await status('POST', '/deploy/claim', 'x'),
                      await status('POST', '/worker/claim', 'x'), await status('POST', '/runtime/controls/a%2Fb/start', red),
                      await status('GET', '/status/', red), await status('GET', '/openapi.json', '')]
            local = (await fri.controller.client.get('/agent/state', headers={'Authorization': 'Bearer ' + fri.token})).status_code
            return reached, hidden, local
    reached, hidden, local = asyncio.run(go())
    assert 404 not in reached and 200 in reached[:2]  # Reachable: the answer is Red's own (200, or a refusal of the body).
    assert hidden == [404] * 6
    assert local == 200  # Fri-facing routes are reached in process only.


def test_the_workers_routes_open_only_with_its_token(tmp_path):
    async def go():
        async with embedded(tmp_path, FRI_WORKER_TOKEN='w' * 32) as fri:
            async def status(path, token):
                async with fri.session.request('POST', fri.outside + path, headers={'Authorization': 'Bearer ' + token}, json={}) as r:
                    return r.status
            worker, red = fri.controller.settings.worker_token, fri.controller.settings.runtime_token
            routes = ['/worker/open', '/worker/claim'] + [
                '/worker/012345abcdef/' + step for step in ('heartbeat', 'usage', 'finish', 'settle')]
            return ([await status(path, worker) for path in routes], [await status(path, red) for path in routes],
                    [await status(path, worker) for path in ('/requests/012345abcdef/approve', '/pause', '/repairs',
                     '/deploy/claim', '/worker/other', '/worker/012345abcdef/approve')])
    mine, reds, hidden = asyncio.run(go())
    assert mine == [200] + [422] * 5 and reds == [401] * 6 and hidden == [404] * 6


@pytest.mark.parametrize('method,path', [('GET', '/status'), ('POST', '/privacy/erase'), ('POST', '/runtime/health'),
                                         ('POST', '/runtime/controls/poll'), ('POST', '/runtime/controls/a/start'),
                                         ('POST', '/runtime/controls/a/finish')])
def test_a_wrong_bearer_on_an_outside_route_is_a_401(tmp_path, method, path):
    async def go():
        async with embedded(tmp_path) as fri:
            for token in ('', 'nope', TOKENS['GENE_RUNTIME_TOKEN'][:-1]):
                async with fri.session.request(method, fri.outside + path, headers={'Authorization': 'Bearer ' + token}, json={}) as r:
                    assert r.status == 401, (token, r.status)
    asyncio.run(go())


def body_schema(spec, method, path):
    operation = spec['paths'][path][method]
    if 'requestBody' not in operation:
        return None
    ref = operation['requestBody']['content']['application/json']['schema']['$ref'].rsplit('/', 1)[1]
    return spec['components']['schemas'][ref]


def test_the_six_request_models_match_the_baseline(tmp_path):
    async def build():
        async with embedded(tmp_path) as fri:
            return fri.controller.app.openapi()
    spec = asyncio.run(build())
    routes = [('get', '/status'), ('post', '/privacy/erase'), ('post', '/runtime/health'), ('post', '/runtime/controls/poll'),
              ('post', '/runtime/controls/{identifier}/start'), ('post', '/runtime/controls/{identifier}/finish')]
    now = {f'{method.upper()} {path}': body_schema(spec, method, path) for method, path in routes}
    assert now == json.loads(GOLDEN.read_text()), 'these payloads are frozen; a change needs a paired Gene release'


def test_a_taken_outside_port_is_an_oserror_and_leaves_no_listener_bound(tmp_path, monkeypatch):
    started = []
    real = serve.start

    async def recording(*args, **kwargs):
        started.append(await real(*args, **kwargs))
        return started[-1]
    monkeypatch.setattr(serve, 'start', recording)
    taken = socket.socket()
    taken.bind(('127.0.0.1', 0))
    taken.listen()
    try:
        async def go():
            # uvicorn's own bind failure is sys.exit(3), which would end the process: serve.start binds the socket itself.
            with pytest.raises(OSError):
                await Controller.start(environment(tmp_path, FRI_CONTROLLER_LISTEN=f'127.0.0.1:{taken.getsockname()[1]}'))
            return [t for t in asyncio.all_tasks() if t is not asyncio.current_task()]
        leftover = asyncio.run(go())
    finally:
        taken.close()
    assert started == []  # The outside listener is the only one, and it never bound,
    assert leftover == []  # so no server task or client is left running.


def test_a_database_symlinked_into_the_data_folder_is_refused(tmp_path):
    (tmp_path / 'data').mkdir()
    (tmp_path / 'state').mkdir()
    (tmp_path / 'data' / 'inside.sqlite3').touch()
    (tmp_path / 'state' / 'link.sqlite3').symlink_to(tmp_path / 'data' / 'inside.sqlite3')
    with pytest.raises(ValueError, match='different directory'):
        settings_from_env(environment(tmp_path, GENE_DB=str(tmp_path / 'state' / 'link.sqlite3')))


def test_the_loop_keeps_turning_while_a_write_waits_on_the_database_lock(tmp_path):
    async def go():
        async with embedded(tmp_path) as fri:
            lock = sqlite3.connect(fri.controller.settings.db)
            lock.execute('BEGIN IMMEDIATE')  # Another writer holds the database.
            ticks = []

            async def beat():
                last = time.monotonic()
                while True:
                    await asyncio.sleep(0.01)
                    ticks.append(time.monotonic() - last)
                    last = time.monotonic()
            heartbeat = asyncio.create_task(beat())
            write = asyncio.create_task(fri.api('POST', '/privacy/erase', {'guild_id': 'guild', 'user_id': '20'}))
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
from fri.fri_protocol import compatible
import fri.fri_agent
from fri.state.embed import Controller

marker = Path(sys.argv[1])
def record(text):
    with marker.open('a') as f:
        f.write(text + '\\n')
_gateway_close, _controller_stop = discord.Client.close, Controller.stop
async def gateway_close(self):
    record('gateway closed')
    await _gateway_close(self)
async def controller_stop(self):
    record('controller stopped')
    await _controller_stop(self)
discord.Client.close, Controller.stop = gateway_close, controller_stop
class Agent:  # Only what setup_hook and close touch; the controller is what is under test.
    def __init__(self, fri): pass
    async def start(self): record('agent started')
    def close(self): record('agent closed')
fri.fri_agent.Agent = Agent
runtime.sessions = lambda client: SimpleNamespace(close_all=lambda: asyncio.sleep(0))
class Runner(runtime.Fri):
    def __init__(self):
        discord.Client.__init__(self, intents=discord.Intents.none())
        self.token = os.environ['GENE_FRI_TOKEN']
        self.guild_id = 1
        self.tree = runtime.FriTree(self)
        self.tree.sync = lambda **k: asyncio.sleep(0)  # No Discord here.
        self.watcher = SimpleNamespace(due=lambda: False)
        self.health = self.owner_reviews = SimpleNamespace(cancel=lambda: None, start=lambda: None)
        self.watching = self.sign_in_notice = self.deciding = self.agent = None
        self.jpcall_calls = self.jpcall_engine = self.jpcall_config = None
    def add_view(self, *a, **k): pass
    def add_dynamic_items(self, *a, **k): pass
    async def keep_watch(self): await asyncio.Event().wait()
    async def start(self, *args, **kwargs):
        await self.setup_hook()  # The real one: controller, agent.
        record('contract ok: outside %s' % self.controller.outside_port)
        await asyncio.Event().wait()
runtime.Fri = Runner
runtime.main()
record('main returned')
'''


def run_entry_point(tmp_path, **more):
    marker = tmp_path / 'marker.txt'
    env = {'PATH': '/usr/bin:/bin', 'PYTHONDONTWRITEBYTECODE': '1', 'PYTHONPATH': str(Path(runtime.__file__).resolve().parents[1]),
           'DISCORD_TOKEN': 'synthetic-unused', **environment(tmp_path), **more}
    process = subprocess.Popen([sys.executable, '-B', '-c', RUNNER, str(marker)], env=env, stdout=subprocess.PIPE,
                               stderr=subprocess.PIPE, text=True)
    return process, marker


def refused(port):
    with pytest.raises(OSError), socket.create_connection(('127.0.0.1', port), timeout=1):
        pass


def test_the_real_entry_point_reaches_the_contract_check_and_shuts_down_in_order(tmp_path):
    process, marker = run_entry_point(tmp_path)
    try:
        deadline = time.monotonic() + 30
        while not (marker.exists() and 'contract ok' in marker.read_text()):
            if process.poll() is not None or time.monotonic() > deadline:
                pytest.fail(f'did not reach the contract check: {process.communicate(timeout=1)}')
            time.sleep(0.05)
        line = [row for row in marker.read_text().splitlines() if 'contract ok' in row][0].split()
        outside = int(line[line.index('outside') + 1])
        process.send_signal(signal.SIGTERM)
        try:
            out = process.communicate(timeout=20)
        except subprocess.TimeoutExpired:
            process.kill()
            pytest.fail(f'did not shut down on SIGTERM: {marker.read_text()!r} {process.communicate()}')
    finally:
        process.kill()
    assert process.returncode == 0, out
    # The gateway stops before the controller, so no event handler calls a controller that is gone.
    rows = marker.read_text().splitlines()
    assert rows[-1] == 'main returned' and rows.index('agent closed') < rows.index('gateway closed') < rows.index('controller stopped')
    refused(outside)


def test_a_controller_that_will_not_configure_refuses_the_cold_start(tmp_path):
    process, marker = run_entry_point(tmp_path, GENE_FRI_TOKEN='short')
    out = process.communicate(timeout=30)
    assert process.returncode != 0 and 'Four distinct service tokens' in out[1], out
    assert not marker.exists() or 'contract ok' not in marker.read_text()


def test_local_client_reads_a_live_database_beside_a_running_controller(tmp_path):
    async def go():
        async with embedded(tmp_path) as fri:
            env = environment(tmp_path)
            async with local_client({'Authorization': 'Bearer ' + fri.token}, env=env) as client:
                status, agent = await client.get('/status'), await client.get('/agent/state')
            async with local_client({'Authorization': 'Bearer ' + fri.token}, env=env) as client:
                bad = await client.get('/status', headers={'Authorization': 'Bearer nope'})
            return status, agent, bad
    status, agent, bad = asyncio.run(go())
    assert status.status_code == 200 and 'active_sha' in status.json()
    assert agent.status_code == 200 and 'config' in agent.json()
    assert bad.status_code == 401
