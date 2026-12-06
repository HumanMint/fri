"""Start and stop the lifted controller inside the Fri process (D-002 step 1)."""
import asyncio
import functools
import logging
import os
import secrets
from pathlib import Path

from ..kernel.epochs import store_maintenance
from . import context_read, read_passes, serve
from .api import create_app
from .config import Settings

LISTEN = 'FRI_CONTROLLER_LISTEN'  # host:port of the outside listener Red reaches.
DEFAULT_LISTEN = '0.0.0.0:8787'
LOG = logging.getLogger(__name__)
# Settings field -> the env name the controller has always read it from, so one environment feeds both.
TEXT = {'guild_id': 'GENE_GUILD_ID', 'owner_id': 'GENE_OWNER_ID', 'workshop_channel_id': 'GENE_WORKSHOP_CHANNEL_ID',
        'history_channel_id': 'GENE_HISTORY_CHANNEL_ID', 'runtime_guild_id': 'GENE_RUNTIME_GUILD_ID',
        'agent_channels': 'FRI_CHANNEL_IDS', 'agent_history_channels': 'FRI_HISTORY_CHANNEL_IDS',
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
    settings = Settings(
        db=db, runtime_token=env.get('GENE_RUNTIME_TOKEN', ''), fri_token=env.get('GENE_FRI_TOKEN', ''),
        # Nobody holds these: the worker and deploy routes are inert and nothing is stored.
        worker_token=secrets.token_urlsafe(32), deploy_token=secrets.token_urlsafe(32),
        web_search_enabled=env.get('FRI_WEB_SEARCH_ENABLED', '').lower() == 'true',
        **{field: env.get(name, '') for field, name in TEXT.items()})
    tokens = [settings.runtime_token, settings.worker_token, settings.deploy_token, settings.fri_token]
    if any(len(token) < 32 for token in tokens) or len(set(tokens)) != 4:  # The rule `Settings.from_env` applies.
        raise ValueError('Four distinct service tokens of at least 32 characters are required')
    return settings


def outside_address(env=os.environ):
    # shortcut: IPv4 or a name only, no bracketed IPv6; upgrade if the outside listener ever binds v6.
    host, _, port = env.get(LISTEN, DEFAULT_LISTEN).rpartition(':')
    if not host or not port.isdigit() or int(port) > 65535:
        raise ValueError(f'{LISTEN} must look like host:port')
    return host, int(port)


class Controller:
    """The controller's app and its two listeners: local for Fri's own calls, outside for Red (routes allowlisted)."""

    def __init__(self, app, settings):
        self.app, self.settings, self.running, self.url, self.outside_port = app, settings, [], '', 0
        self.maintenance = None

    async def maintain(self):
        """The store's housekeeping (`read_passes`): once now, then on a timer, through the kernel's admitted entry
        point. A failed pass is logged by its kind and tried again; the reads filter, so nothing waits on it."""
        store = self.app.state.store
        while True:
            try:
                for name in context_read.ORDER:
                    more = True
                    while more:  # one batch per admission: a read that waited for it starts before the next
                        more = await store_maintenance(functools.partial(read_passes.run_batch, store, name))
                        await asyncio.sleep(read_passes.PAUSE)
            except asyncio.CancelledError:
                raise
            except Exception as fault:
                LOG.warning('the store maintenance pass failed: %s', type(fault).__name__)
            await asyncio.sleep(read_passes.INTERVAL)

    @classmethod
    async def start(cls, env=os.environ):
        settings, outside = settings_from_env(env), outside_address(env)
        # The store's migrations block on SQLite, so they run off the loop.
        self = cls(await asyncio.to_thread(create_app, settings), settings)
        try:
            self.running.append(await serve.start(self.app))
            self.url = f'http://127.0.0.1:{self.running[0][2]}'
            self.running.append(await serve.start(serve.Allowlist(self.app), *outside))
            self.outside_port = self.running[1][2]
            self.maintenance = asyncio.create_task(self.maintain())
        except BaseException:
            await self.stop()
            raise
        return self

    async def stop(self):
        if self.maintenance:
            self.maintenance.cancel()
            await asyncio.gather(self.maintenance, return_exceptions=True)
            self.maintenance = None
        if self.running:  # Reverse of start; one server failing to stop still lets the others stop.
            server, task, _ = self.running.pop()
            try:
                await serve.stop(server, task)
            finally:
                await self.stop()
