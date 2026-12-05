"""The Lab: the live half of the simulation, built and tested against fakes only.

A private Discord server with three dev bots (dev Fri, puppet 1, puppet 2). Only coordinators E or F run it live;
nothing here is run against Discord by a test. The guards are in code:

- Before any other call a bot asks Discord (REST) for its server list. Dev Fri and puppet 2 are refused unless the
  list is exactly the Lab server; puppet 1 (owner decision 14) unless it is exactly two servers, one the Lab.
  The REST layer reduces the list to (count, has the Lab server): another server's ID never leaves it.
- A refused token gets no gateway session. Puppets never open a gateway connection (REST only).
- Every write re-checks that its channel belongs to the Lab server. Events from any other server are dropped
  before a handler or a log line.
- Paths come from the environment, never values; a token or the Lab server ID is never logged or put in a message.
- The harness stops only the controller it started, through its own Popen handle (terminate, then wait).
"""

import logging
import re
import subprocess
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import quote, urlsplit

log = logging.getLogger('fri.lab')

TOKEN_FILES = {'dev': 'FRI_LAB_DEV_TOKEN_FILE', 'puppet1': 'FRI_LAB_PUPPET1_TOKEN_FILE',
               'puppet2': 'FRI_LAB_PUPPET2_TOKEN_FILE'}
GUILD_FILE = 'FRI_LAB_GUILD_ID_FILE'
SERVERS = {'dev': 1, 'puppet1': 2, 'puppet2': 1}  # How many servers each bot may be in (puppet 1's other is not ours).
SERVER_EVENTS = ('GUILD_CREATE', 'GUILD_UPDATE', 'GUILD_DELETE')  # These carry the server's ID as `id`.
INTENTS_REFUSED = 4014  # Gateway close code: a privileged intent is not switched on in the developer portal.


class LabRefused(RuntimeError):
    """A refusal. Its text never holds a token or a server ID: only roles and counts."""


class GatewayClosed(Exception):
    def __init__(self, code):
        super().__init__(f'gateway closed ({code})')
        self.code = code


async def discord_call(token, method, path, body=None):  # Not run by any test: the one door to the network.
    import aiohttp
    async with aiohttp.ClientSession() as session, session.request(
            method, 'https://discord.com/api/v10'+path, json=body,
            headers={'Authorization': 'Bot '+token}) as response:
        if response.status >= 300:
            raise LabRefused(f'Discord answered {response.status} to {method}')  # Never the path or the body.
        return await response.json() if response.content_type == 'application/json' else None


class Bot:
    """One Lab bot's REST door. The token stays in here; `repr` shows only the role."""

    def __init__(self, role, token, call, lab_id, record):
        self.role, self._token, self._call, self._lab_id, self._record, self.dropped = role, token, call, lab_id, record, 0

    def __repr__(self):
        return f'Bot({self.role})'

    async def servers(self):
        """(how many servers, whether the Lab server is one of them): the IDs never leave this method."""
        data = await self._call(self._token, 'GET', '/users/@me/guilds', None)
        return len(data), sum(str(server['id']) == self._lab_id for server in data) == 1

    async def check(self):
        """The server-list check; the first call a bot makes. A failure of any kind refuses."""
        try:
            count, has_lab = await self.servers()
        except Exception:  # No `from exc`: a transport error may quote the request.
            count = None
        if count is None:
            raise LabRefused(f'{self.role}: could not read the server list')
        if not (has_lab and count == SERVERS[self.role]):
            what = 'exactly the Lab server' if SERVERS[self.role] == 1 else 'exactly two servers, one of them the Lab server'
            raise LabRefused(f'{self.role} refused: its server list must be {what}, and has {count}')
        log.info('lab: %s checked', self.role)

    async def _write(self, kind, channel_id, method, path, body=None, **record):
        """Every write: the channel must belong to the Lab server, asked again each time."""
        try:
            channel = await self._call(self._token, 'GET', f'/channels/{channel_id}', None)
            in_lab = str(channel.get('guild_id')) == self._lab_id
        except Exception:
            in_lab = False
        if not in_lab:
            raise LabRefused(f'{self.role}: {kind} refused, the channel is not known to be in the Lab server')
        result = await self._call(self._token, method, path, body)
        self._record({'bot': self.role, 'kind': kind, **record})
        log.info('lab: %s %s', self.role, kind)
        return result

    async def send(self, channel_id, text):
        return await self._write('send', channel_id, 'POST', f'/channels/{channel_id}/messages',
                                 {'content': text}, text=text)

    async def react(self, channel_id, message_id, emoji):
        return await self._write('react', channel_id, 'PUT', f'/channels/{channel_id}/messages/{message_id}/reactions/'
                                 f'{quote(emoji)}/@me', emoji=emoji)

    async def edit(self, channel_id, message_id, text):
        return await self._write('edit', channel_id, 'PATCH', f'/channels/{channel_id}/messages/{message_id}',
                                 {'content': text}, text=text)

    async def pin(self, channel_id, message_id):
        return await self._write('pin', channel_id, 'PUT', f'/channels/{channel_id}/messages/pins/{message_id}')

    async def delete(self, channel_id, message_id):
        return await self._write('delete', channel_id, 'DELETE', f'/channels/{channel_id}/messages/{message_id}')


def lab_only(event, lab_id):
    """The gateway dispatch if it is about the Lab server (READY's server list cut to it), else None."""
    kind, data = event.get('t'), event.get('d') or {}
    if kind == 'READY':
        return {**event, 'd': {**data, 'guilds': [g for g in data.get('guilds', []) if str(g.get('id')) == lab_id]}}
    server = data.get('id') if kind in SERVER_EVENTS else data.get('guild_id')
    return event if server is not None and str(server) == lab_id else None  # No server (a DM) is not the Lab.


async def connect_dev(bot, lab_id, open_gateway, handler):
    """Check the server list, then run the dev bot's gateway session; every handler call is about the Lab only.

    `open_gateway(token)` yields dispatch dicts (`{'t', 'd'}`) and may raise GatewayClosed. No retry loop here: a
    refused privileged intent stops the run with what to switch on."""
    await bot.check()
    closed = None
    try:
        async for event in open_gateway(bot._token):
            if (kept := lab_only(event, lab_id)) is None:
                bot.dropped += 1
            else:
                await handler(kept)
    except GatewayClosed as exc:
        closed = exc.code
    if closed == INTENTS_REFUSED:
        raise LabRefused('dev: Discord refused the privileged intents; switch on Message Content and Server Members '
                         'for the dev bot in the developer portal, then run again')
    if closed is not None:
        raise LabRefused(f'dev: the gateway closed ({closed}); not retried')


@dataclass
class LabScenario:
    name: str
    needs: tuple  # Bot roles the scenario uses.
    steps: tuple = ()


class Lab:
    """The configured bots, from four file paths in the environment. A bot with no path is held back."""

    def __init__(self, environ, call=discord_call):
        if not environ.get(GUILD_FILE):
            raise LabRefused(f'{GUILD_FILE} is not set')
        lab_id = Path(environ[GUILD_FILE]).read_text().strip()
        if not re.fullmatch(r'\d{17,20}', lab_id):
            raise LabRefused(f'{GUILD_FILE} does not hold a server ID')
        self.transcript, self.started = [], {}
        self.bots = {role: Bot(role, Path(environ[var]).read_text().strip(), call, lab_id, self.transcript.append)
                     for role, var in TOKEN_FILES.items() if environ.get(var)}
        self.lab_id = lab_id

    def __repr__(self):
        return f'Lab({sorted(self.bots)})'

    async def start(self, *roles):
        """Check each configured bot in turn; the first refusal stops the run. Puppets get no gateway at all."""
        for role in roles or self.bots:
            await self.bots[role].check()
            self.started[role] = self.bots[role]

    def plan(self, scenarios):
        """(scenarios whose bots all started, [(name, why skipped)])."""
        runnable, skipped = [], []
        for scenario in scenarios:
            missing = sorted(set(scenario.needs)-set(self.started))
            if missing:
                skipped.append((scenario.name, 'needs '+', '.join(missing)+', not started'))
            else:
                runnable.append(scenario)
        return runnable, skipped


class Controller:
    """The throwaway local controller the harness starts. It is stopped through this handle and no other way."""

    def __init__(self, argv, url, popen=subprocess.Popen, **options):
        if urlsplit(url).hostname not in ('127.0.0.1', 'localhost', '::1'):
            raise LabRefused('the Lab talks to a local controller only')
        self.argv, self.url, self._popen, self._options, self._process = argv, url, popen, options, None

    def __enter__(self):
        self._process = self._popen(self.argv, **self._options)
        return self

    def __exit__(self, *exc):
        process, self._process = self._process, None
        process.terminate()
        try:
            process.wait(timeout=30)
        except subprocess.TimeoutExpired:  # Nothing stronger is sent: stopping it is left to a person.
            raise LabRefused('the Lab controller did not exit after terminate(); stop it by hand') from None
