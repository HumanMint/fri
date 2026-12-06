"""The Lab: the live half of the simulation, built and tested against fakes only.

A private Discord server with three dev bots (dev Fri, puppet 1, puppet 2). Only coordinators E or F run it live;
nothing here is run against Discord by a test. The guards are in code:

- Before any other call a bot asks Discord (REST) for its server list. Dev Fri and puppet 2 are refused unless the
  list is exactly the Lab server; puppet 1 (owner decision 14) unless it is exactly two servers, one the Lab.
  The REST layer reduces the list to (count, has the Lab server): another server's ID never leaves it. Every other
  REST call, a channel lookup included, is refused until a check has passed, and any refusal clears the pass.
- A refused token gets no gateway session. Only the dev bot opens one; puppets are REST only.
- Every write re-checks that its channel belongs to the Lab server. Events from any other server are dropped
  before a handler or a log line.
- Paths come from the environment, never values; a token, the Lab server ID or a path is never logged, put in a
  message or an error: every exception that leaves this module is a LabRefused with fixed text and no cause chain.
- The harness stops only the controller it started, through its own Popen handle (terminate, then wait).
"""

import asyncio
import logging
import re
import socket
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import quote, urlsplit

log = logging.getLogger('fri.lab')

GUILDS = '/users/@me/guilds'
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
            method, 'https://discord.com/api/v10'+path, json=body, allow_redirects=False,
            headers={'Authorization': 'Bot '+token}) as response:
        if response.status >= 300:
            raise LabRefused(f'Discord answered {response.status} to {method}')  # Never the path or the body.
        return await response.json() if response.content_type == 'application/json' else None


def read_setting(environ, variable):
    """A file named by an environment variable: its text, or a refusal that names the variable, never the path."""
    try:
        return Path(environ[variable]).read_text().strip()
    except (OSError, UnicodeDecodeError):
        pass  # No `from exc`: the error text holds the path.
    raise LabRefused(f'{variable} could not be read')


class Bot:
    """One Lab bot's REST door. The token stays in here; `repr` shows only the role."""

    def __init__(self, role, token, call, lab_id, record, secrets=()):
        self.role, self._token, self._call, self._lab_id, self._record, self.dropped = role, token, call, lab_id, record, 0
        self._authorized = False  # Set only by a passed check(), cleared by any refusal.
        self._generation = 0  # Which check() is the latest: an older one's answer is never applied.
        self._writing = asyncio.Lock()  # Held across each authorized REST call: a check waits for a write in flight.
        self._secrets = secrets  # Every configured token and file path (shared with the Lab; read live).

    def __repr__(self):
        return f'Bot({self.role})'

    async def _send(self, op, method, path, body=None):
        try:
            return await self._call(self._token, method, path, body)
        except Exception:  # A LabRefused from the transport too: its text is the transport's, not ours.
            pass  # No `from exc`: a transport error may quote the token, the request or the server ID.
        raise LabRefused(f'{self.role}: {op} failed')

    async def _rest(self, op, method, path, body=None):
        """Every REST call but the check's own. The pass is read under the lock a check waits on, so a call in flight
        ends before a newer check begins, and none starts once that check is pending or has refused."""
        refused = LabRefused(f'{self.role}: {op} refused, the server-list check has not passed')
        if not self._authorized:  # A pending or refused check: refuse now, don't queue behind a write in flight.
            raise refused
        async with self._writing:
            if not self._authorized:
                raise refused
            return await self._send(op, method, path, body)

    async def servers(self):
        """(how many servers, whether the Lab server is one of them): the IDs never leave this method."""
        data = await self._send('server list', 'GET', GUILDS)
        return len(data), sum(str(server['id']) == self._lab_id for server in data) == 1

    async def check(self):
        """The server-list check; the first call a bot makes. A failure of any kind refuses."""
        self._authorized = False
        self._generation += 1
        mine = self._generation
        async with self._writing:  # A write that started under the last pass ends first; none starts meanwhile.
            pass
        try:
            count, has_lab = await self.servers()
        except Exception:  # No `from exc`: a transport error may quote the request.
            count = None
        if count is None:
            raise LabRefused(f'{self.role}: could not read the server list')
        if mine != self._generation:  # A newer check began meanwhile; its answer decides, not this older one's.
            raise LabRefused(f'{self.role}: a newer server-list check superseded this one')
        if not (has_lab and count == SERVERS[self.role]):
            what = 'exactly the Lab server' if SERVERS[self.role] == 1 else 'exactly two servers, one of them the Lab server'
            raise LabRefused(f'{self.role} refused: its server list must be {what}, and has {count}')
        self._authorized = True
        log.info('lab: %s checked', self.role)

    async def _write(self, kind, channel_id, method, path, body=None, **record):
        """Every write: the channel must belong to the Lab server, asked again each time. Text that holds the Lab
        server ID (a message link) or a token is refused, not redacted, so it never reaches Discord or the record."""
        secrets = {self._lab_id, self._token, *self._secrets} - {''}
        if any(secret in str(value) for value in record.values() for secret in secrets):
            raise LabRefused(f'{self.role}: {kind} refused, its text holds a secret')
        try:
            channel = await self._rest('channel lookup', 'GET', f'/channels/{channel_id}')
            in_lab = str(channel.get('guild_id')) == self._lab_id
        except Exception:
            in_lab = False
        if not in_lab:
            raise LabRefused(f'{self.role}: {kind} refused, the channel is not known to be in the Lab server')
        result = await self._rest(kind, method, path, body)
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


async def connect_dev(bot, open_gateway, handler):
    """Check the server list, then run the dev bot's gateway session; every handler call is about the checked Lab only.

    Only the dev bot gets a gateway, and the Lab server is the one the bot was checked against. `open_gateway(token)`
    yields dispatch dicts (`{'t', 'd'}`) and may raise GatewayClosed. No retry loop here: a refused privileged
    intent stops the run with what to switch on. Any other failure is a fixed-text refusal."""
    if bot.role != 'dev':
        raise LabRefused(f'{bot.role}: only the dev bot opens a gateway session')
    await bot.check()
    closed, failed = None, False
    try:
        async for event in open_gateway(bot._token):
            if (kept := lab_only(event, bot._lab_id)) is None:
                bot.dropped += 1
            else:
                await handler(kept)
    except GatewayClosed as exc:
        closed = exc.code
    except Exception:
        failed = True  # No `from exc`: the error text may hold the token, a server ID or message text.
    if failed:
        raise LabRefused('dev: the gateway session failed; not retried')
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
        lab_id = read_setting(environ, GUILD_FILE)
        if not re.fullmatch(r'\d{17,20}', lab_id):
            raise LabRefused(f'{GUILD_FILE} does not hold a server ID')
        self.transcript, self.started = [], {}
        self._secrets = [environ[GUILD_FILE]]  # Paths, then tokens: no bot's text may hold another's secret.
        self.bots = {}
        for role, var in TOKEN_FILES.items():
            if environ.get(var):
                self._secrets += [environ[var], read_setting(environ, var)]
                self.bots[role] = Bot(role, self._secrets[-1], call, lab_id, self.transcript.append, self._secrets)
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


def _listening(host, port):
    """The default readiness probe: something accepts a connection on the controller's loopback port."""
    try:
        with socket.create_connection((host, port), timeout=1):
            return True
    except (ConnectionRefusedError, TimeoutError):
        return False


def _refuse_without_context(message):
    error = LabRefused(message)
    try:
        raise error
    finally:
        error.__context__ = None  # Cleanup can run while a startup or scenario error is still active.


class Controller:
    """The throwaway local controller the harness starts. It is stopped through this handle and no other way."""

    def __init__(self, argv, url, popen=subprocess.Popen, probe=None, tries=50, pause=0.2, **options):
        parts = urlsplit(url)
        if parts.hostname not in ('127.0.0.1', 'localhost', '::1'):
            raise LabRefused('the Lab talks to a local controller only')
        self.argv, self.url, self._popen, self._options, self._process = argv, url, popen, options, None
        self._probe, self._tries, self._pause = probe or (lambda url: _listening(parts.hostname, parts.port)), tries, pause

    def _answers(self):
        try:
            return self._probe(self.url)
        except Exception:
            pass  # The probe may put a path in its error.
        _refuse_without_context('the Lab controller readiness probe failed')

    def __enter__(self):
        """Start the child and hand the endpoint over only once a probe answers while that child is still alive."""
        if self._answers():  # A listener that was there first could answer for a child that is still starting.
            raise LabRefused('something already answers at the controller address; the Lab does not start one there')
        try:
            self._process = self._popen(self.argv, **self._options)
        except Exception:
            self._process = None  # No `from exc`: the error text holds the executable's path.
        if self._process is None:
            raise LabRefused('the Lab controller could not be started')
        try:
            for _ in range(self._tries):
                if self._process.poll() is not None:
                    raise LabRefused('the Lab controller exited at startup')
                if self._answers() and self._process.poll() is None:
                    return self
                time.sleep(self._pause)
            raise LabRefused('the Lab controller was not ready in time')
        except BaseException:
            self.__exit__()  # Stopped through the handle it was started with, then the refusal goes on.
            raise

    def __exit__(self, *exc):
        process, self._process = self._process, None
        process.terminate()
        try:
            process.wait(timeout=30)
        except subprocess.TimeoutExpired:  # Nothing stronger is sent: stopping it is left to a person.
            pass
        else:
            return
        _refuse_without_context('the Lab controller did not exit after terminate(); stop it by hand')
