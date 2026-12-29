"""Start and stop the lifted controller inside the Fri process (D-002 step 1)."""
import asyncio
import os
import secrets
from pathlib import Path

import httpx

from . import serve
from .api import create_app
from .config import Settings

LISTEN = 'FRI_CONTROLLER_LISTEN'  # host:port of the outside listener Red reaches.
DEFAULT_LISTEN = '0.0.0.0:8787'
# Settings field -> the env name the controller has always read it from, so one environment feeds both.
TEXT = {'guild_id': 'GENE_GUILD_ID', 'owner_id': 'GENE_OWNER_ID', 'workshop_channel_id': 'GENE_WORKSHOP_CHANNEL_ID',
        'runtime_guild_id': 'GENE_RUNTIME_GUILD_ID', 'agent_channels': 'FRI_CHANNEL_IDS',
        'agent_history_channels': 'FRI_HISTORY_CHANNEL_IDS',
        'agent_role_id': 'FRI_LEARNING_ROLE_ID', 'test_guild_id': 'FRI_TEST_GUILD_ID',
        'test_channel_id': 'FRI_TEST_CHANNEL_ID', 'command_channel_id': 'GENE_COMMAND_CHANNEL_ID',
        'meme_channel_ids': 'FRI_MEME_CHANNEL_IDS', 'status_context_channels': 'FRI_STATUS_CONTEXT_CHANNEL_IDS'}


def settings_from_env(env=os.environ):
    """The controller's Settings from Fri's environment; `Settings.from_env` stays as lifted and is not used."""
    if not env.get('GENE_DB'):
        raise ValueError('GENE_DB must be set: the controller database lives on its own mount')
    db = Path(env['GENE_DB']).resolve()  # The file itself, so a symlink into FRI_DATA is caught too.
    folder, data = db.parent, Path(env.get('FRI_DATA', '/data')).resolve()
    if folder == data or data in folder.parents or folder in data.parents:
        raise ValueError('GENE_DB must be in a different directory from FRI_DATA, not the same or nested')
    worker = env.get('FRI_WORKER_TOKEN', '')
    settings = Settings(
        db=db, runtime_token=env.get('GENE_RUNTIME_TOKEN', ''), fri_token=env.get('GENE_FRI_TOKEN', ''),
        # Nobody holds the random ones: the deploy routes are inert, and without a coding worker so are its routes.
        worker_token=worker or secrets.token_urlsafe(32), worker=bool(worker), deploy_token=secrets.token_urlsafe(32),
        web_search_enabled=env.get('FRI_WEB_SEARCH_ENABLED', '').lower() == 'true',
        **{field: env.get(name, '') for field, name in TEXT.items()})
    tokens = [settings.runtime_token, settings.worker_token, settings.deploy_token, settings.fri_token]
    if any(len(token) < 32 for token in tokens) or len(set(tokens)) != 4:  # The rule `Settings.from_env` applies.
        raise ValueError('Four distinct service tokens of at least 32 characters are required')
    return settings


class TimedASGITransport(httpx.ASGITransport):
    """httpx's in-process transport ignores timeouts; this one gives up on a stalled handler, as a socket would."""

    def __init__(self, *args, timeout=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.timeout, self.store = timeout, self.app.state.store

    async def handle_async_request(self, request):
        async with asyncio.timeout(self.timeout):
            return await super().handle_async_request(request)

    async def aclose(self):  # With its client: a controller's, or local_client's.
        self.store.close()


def local_client(headers, *, env=os.environ, timeout=30.0):
    """An httpx client for the evals and patch notes: the controller in their own process, on GENE_DB."""
    return httpx.AsyncClient(
        transport=TimedASGITransport(app=create_app(settings_from_env(env)), raise_app_exceptions=False, timeout=timeout),
        base_url='http://local', headers=headers, timeout=timeout, trust_env=False)


def outside_address(env=os.environ):
    # shortcut: IPv4 or a name only, no bracketed IPv6; upgrade if the outside listener ever binds v6.
    host, _, port = env.get(LISTEN, DEFAULT_LISTEN).rpartition(':')
    if not host or not port.isdigit() or int(port) > 65535:
        raise ValueError(f'{LISTEN} must look like host:port')
    return host, int(port)


class Controller:
    """The controller's app: called in process by Fri, and one outside listener for Red and the coding
    worker (routes allowlisted)."""

    def __init__(self, app, settings):
        self.app, self.settings, self.server, self.outside_port, self.signals = app, settings, None, 0, app.state.control_signals
        self.client = httpx.AsyncClient(transport=TimedASGITransport(app=app, raise_app_exceptions=False, timeout=20.0),
                                        base_url='http://local', timeout=20.0)

    @classmethod
    async def start(cls, env=os.environ, *, poll_wait=8.0):
        settings, outside = settings_from_env(env), outside_address(env)
        # The store's migrations block on SQLite, so they run off the loop.
        self = cls(await asyncio.to_thread(create_app, settings, poll_wait=poll_wait), settings)
        try:
            routes = serve.RED_ROUTES + (serve.WORKER_ROUTES if settings.worker else ())
            *self.server, self.outside_port = await serve.start(serve.Allowlist(self.app, routes), *outside)
        except BaseException:
            await self.stop()
            raise
        return self

    async def stop(self):
        self.signals.close()  # First: a parked poll would hold the graceful stop.
        server, self.server = self.server, None
        try:
            if server:
                await serve.stop(*server)
        finally:
            await self.client.aclose()
