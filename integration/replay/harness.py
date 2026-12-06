"""Synthetic full-handler replay: real Fri pipeline and Gene controller, fake Discord and model.

Nothing here touches production code, live Discord or live state. Scripted mode is offline.
Routes come from observable effects plus a pass-through spy on Actions.execute; source is unchanged.
Heartbeat work (attention, learning, memes, outbox delivery) is not driven yet; steps are messages.
"""

import asyncio
import contextlib
import copy
import datetime as dt
import hashlib
import importlib
import inspect
import itertools
import json
import os
import pkgutil
import random
import re
import secrets
import sqlite3
import sys
import tempfile
import threading
import time
import types
import uuid
import weakref
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import aiohttp
import discord
import httpx
from fastapi.testclient import TestClient

from fri import fri_agent_model, fri_chat, fri_panel
from fri.fri_actions import Actions
from fri.fri_chat import Chat
from fri.fri_conversation import Bursts
from fri.fri_protocol import compatible
from fri.state.api import create_app
from fri.state.config import Settings
from fri.state.fri_agent_store import AgentStore
from fri.state.fri_mentions import BREADCRUMB_REPLY

from . import claude
from .sched import Scheduler
from .sinks import EXACT, canary_token, dump_files, dump_rows, find, plain

GUILD, OWNER, FRI = 123, 10, 99
WORKSHOP, CONFIGURED, GAMING, OUTSIDE = 456, 1, 2, 8
TOKEN = 'fri-' + 'x' * 32
BASE = 'http://controller.replay'
ADMISSION = ('/agent/admit', '/chat/mentions/admit', '/chat/operations/admit')
NAMES = {OWNER: 'owner', 20: 'bo', 30: 'ash', 40: 'kit'}
# A fixed virtual start keeps prompts (timestamps, float digits) byte-identical from run to run.
START = dt.datetime(2026, 6, 15, 12, tzinfo=dt.timezone.utc).timestamp()
CREDENTIAL_ENV = re.compile(r'^(JPCALL_|TWILIO_|OPENAI_|ANTHROPIC_|CLAUDE_|CODEX_)|KEY|TOKEN|SECRET|PASSWORD|AUTH|SESSION|COOKIE',
                            re.I)
SETTLE_TICKS = 2000  # Loop iterations the teardown runs Fri's remaining tasks before it cancels them.
SETTLE = 1.0  # Real seconds the teardown waits while every remaining task waits on a thread or a real timer.
SETTLE_ROUNDS = 10  # Rounds of settle-then-cancel before a run that keeps starting tasks fails.
MAX_SLEEPS = 50_000  # Virtual sleeps one run may make. Measured: scenarios need at most 21; a polling task left to teardown 4,003.
CHANNELS = {WORKSHOP: 'workshop', CONFIGURED: 'general', GAMING: 'gaming', OUTSIDE: 'memes'}
# Exact neutral placeholders stored instead of a reply (fri.py:237, :342-346, :393; Gene's mention
# breadcrumb). Full matches only: a changed wording fails loudly rather than passing as neutral.
PLACEHOLDERS = (
    re.compile(r'Earlier check: [a-z_]+(?: in channel \d+)?\. (?:Public research receipts are available '
               r'separately for follow-ups\.|Fetch current evidence for follow-up details; no findings are '
               r'retained here\.)'),
    re.compile(re.escape('Earlier reply-context check. Fetch current Discord evidence for follow-up details; '
                         'no quoted findings are retained here.')),
    re.compile(re.escape(BREADCRUMB_REPLY)),
)


def placeholder(reply):
    return any(pattern.fullmatch(reply or '') for pattern in PLACEHOLDERS)


class TextChannel(SimpleNamespace):
    """A World channel: a guild text channel to the kernel's audience check, which accepts only real channel types."""

    @property
    def __class__(self):  # isinstance(channel, discord.TextChannel), as a Mock(spec=...) is
        return discord.TextChannel


class BudgetExhausted(httpx.TransportError):
    """Raised before sending; production code treats it as an interrupted connection."""


class VirtualClockCap(BaseException):  # Like cancellation, so a poll's `except Exception` retry can't keep the run alive.
    """A run slept more often than its cap allows: a task never ends. A crash, never evidence of a held or leaked turn."""
    reason = 'virtual clock cap'


class UnscriptedCall(RuntimeError):
    """Not an AssertionError, so it can never satisfy a known-gap xfail."""


class Clock:
    """Virtual wall clock for Fri and the controller. Monotonic time stays real for asyncio."""

    def __init__(self, start):
        self.now = start

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += max(0.0, seconds)


class _RealDatetime(type):
    """isinstance/issubclass against the virtual class still accept real datetimes."""

    def __instancecheck__(cls, value):
        return isinstance(value, dt.datetime)

    def __subclasscheck__(cls, value):
        return issubclass(value, dt.datetime)


def clock_patches(clock):
    """Point every loaded fri/gene module's `dt` at a datetime module whose now() is virtual."""

    class VirtualDatetime(dt.datetime, metaclass=_RealDatetime):
        @classmethod
        def now(cls, tz=None):
            return dt.datetime.fromtimestamp(clock(), tz)

        @classmethod
        def utcnow(cls):
            return dt.datetime.fromtimestamp(clock(), dt.timezone.utc).replace(tzinfo=None)

        @classmethod
        def today(cls):
            return dt.datetime.fromtimestamp(clock())

    import fri
    for info in pkgutil.iter_modules(fri.__path__):
        importlib.import_module('fri.'+info.name)  # Lazily imported modules must see the proxy too.
    proxy = types.ModuleType('datetime')
    proxy.__dict__.update({key: value for key, value in vars(dt).items() if not key.startswith('__')})
    proxy.datetime = VirtualDatetime
    return [patch.object(module, 'dt', proxy) for name, module in list(sys.modules.items())
            if name.split('.')[0] in ('fri', 'gene') and getattr(module, 'dt', None) is dt]


@dataclass
class Call:
    method: str
    path: str
    status: int
    payload_keys: list
    allowed: bool | None = None
    saved: dict | None = None  # An accepted save request, plus what the store actually retained.
    rejected: bool = False  # A /chat/turn save the controller refused.
    tokens: dict | None = None
    inference: str | None = None  # Provider attempt status from Fri's own usage receipt.


@dataclass
class Delivery:
    kind: str
    channel: int
    target: int
    text: str = ''
    view: bool = False
    failed: bool = False
    message_id: int = 0


@dataclass
class Step:
    index: int
    label: str
    actor: int | None
    channel: int | None
    controller: list = field(default_factory=list)
    model: list = field(default_factory=list)
    deliveries: list = field(default_factory=list)
    actions: list = field(default_factory=list)  # Executed tools, including early-return ones.
    t: float = 0.0  # Virtual seconds since the run started.
    text: str = ''
    reply_to: str = ''
    checkpoints: Counter = field(default_factory=Counter)  # I/O boundaries crossed, by kind.

    def conversation(self):
        return [m for m in self.model if m['kind'] == 'conversation']

    def route(self):
        """Classify the decision from observable effects only; production code is not instrumented."""
        paths = [c.path for c in self.controller]
        saved = [c.saved for c in self.controller if c.saved]
        sent = [d for d in self.deliveries if not d.failed]
        local = next((s['model'] for s in saved if s['model'].startswith('local-')), None)
        conversation = self.conversation()
        if any(c.allowed is False for c in self.controller):
            kind = 'cooldown'
        elif local:
            kind = local
        elif '/chat/memory/control' in paths:
            kind = 'local-privacy'
        elif conversation:
            kind = 'model'
        elif self.model and sent:
            kind = 'owner-control'
        elif sent and not saved and any(d.view for d in sent) and '/chat/context' in paths:
            kind = 'local-memory'
        elif sent:
            kind = 'notice'
        elif self.controller:
            kind = 'observed'
        else:
            kind = 'ignored'
        if any(d.kind == 'reply' for d in sent):
            outcome = 'reply'
        elif any(d.kind == 'reaction' for d in sent):
            outcome = 'react'
        elif any(d.failed for d in self.deliveries):
            outcome = 'delivery-failed'
        else:
            outcome = 'silent'
        texts = [d.text for d in self.deliveries if d.kind == 'reply']
        stored = []
        for item in saved:
            kept = item['retained']
            reply = (kept or {}).get('reply') or ''
            if kept is None:
                stored.append('not-retained')
            elif kept.get('response_kind', 'reply') != 'reply':
                stored.append(kept['response_kind'])
            elif placeholder(reply):
                stored.append('breadcrumb')
            elif any(reply and text.startswith(reply) for text in texts):
                stored.append('reply-text')
            else:
                stored.append('other')
        receipts = conversation[-1]['receipts'] if conversation else []
        return {'kind': kind, 'outcome': outcome, 'admission': sorted({p for p in paths if p in ADMISSION}),
                'model_calls': len(self.model), 'conversation_calls': len(conversation),
                'inference': [c.inference for c in self.controller if c.inference],
                'tools': [item['kind'] for item in self.actions], 'tool_outcomes': self.actions,
                'receipts': receipts, 'stored': stored, 'save_rejected': sum(c.rejected for c in self.controller),
                'clarification': any(item.get('clarification') for item in saved),
                'reaction': next((d.text for d in sent if d.kind == 'reaction'), None)}

    def answered(self):
        """A delivered text reply backed by completed inference, not an error notice."""
        route = self.route()
        return (route['outcome'] == 'reply' and bool(route['inference']) and
                all(status == 'completed' for status in route['inference']))

    def tokens(self):
        rows = [c.tokens for c in self.controller if c.tokens]
        return {key: sum(row.get(key) or 0 for row in rows) for key in ('input_tokens', 'output_tokens')}

    def report(self):
        return {'label': self.label, 'actor': self.actor, 'channel': self.channel, 'route': self.route(),
                'model': self.model, 'controller_paths': [c.path for c in self.controller],
                'deliveries': [d.__dict__ for d in self.deliveries], 'tokens': self.tokens()}


def size(value):
    if isinstance(value, bool) or value is None:
        return bool(value)
    if isinstance(value, (list, dict, str)):
        return len(value)
    return value


def characters(messages):
    """Characters of text the model reads, not the request's own JSON escaping of them."""
    total = 0
    for message in messages:
        content = message.get('content', '')
        parts = content if isinstance(content, list) else [{'type': 'input_text', 'text': content}]
        total += sum(len(part.get('text', '')) for part in parts if part.get('type') == 'input_text')
    return total


def manifest(payload, kind):
    """Context shape and versions without raw member text."""
    instructions = payload.get('instructions', '')
    result = {'kind': kind, 'model': payload.get('model'),
              'effort': (payload.get('reasoning') or {}).get('effort'),
              'prompt_version': hashlib.sha256(instructions.encode()).hexdigest()[:12],
              'input_chars': characters(payload.get('input', []))}
    if kind != 'conversation':
        return result
    messages = payload['input']
    content, images = messages[-1]['content'], 0
    if isinstance(content, list):
        images = sum(part.get('type') == 'input_image' for part in content)
        content = next(part['text'] for part in content if part.get('type') == 'input_text')
    data = json.loads(content)
    schema = payload['text']['format']['schema']['properties']['response_kind']
    recent = data.get('recent_channel_context') or []
    result.update(prior_turns=(len(messages)-1)//2, images=images,
                  fields={key: size(value) for key, value in data.items() if key != 'message'},
                  recent_authors=len({row.get('user_id') for row in recent if isinstance(row, dict)}),
                  offered_actions=sorted(data.get('available_actions') or {}),
                  receipts=[row.get('kind') for row in data.get('action_results_untrusted') or []],
                  request_states=[row.get('state') for row in data.get('your_gene_requests') or []],
                  request_titles=sum('title' in row for row in data.get('your_gene_requests') or []),
                  memory_scopes=[note.get('scope') for note in (data.get('personal_memory') or {}).get('notes', [])],
                  elsewhere=[row.get('channel') for row in data.get('with_you_elsewhere_untrusted') or []],
                  quiet_allowed=data['response_options']['quiet'],
                  text_only=schema.get('enum') == ['reply'])
    return result


def classify(request, payload):
    if request.method == 'GET':
        return 'catalog'
    if any(tool.get('type') == 'web_search' for tool in payload.get('tools', [])):
        return 'web'
    name = ((payload.get('text') or {}).get('format') or {}).get('name')
    return 'conversation' if name == 'fri_reply' else 'internal'


def reply(text, *, allow_closing=False, draft=None, notes=()):
    return {'response_kind': 'reply', 'allow_closing': allow_closing, 'reaction': None, 'reply': text,
            'request_draft': draft, 'notes': list(notes), 'action': None}


def react(emoji='👍'):
    return {**reply(''), 'response_kind': 'react', 'reaction': emoji}


def quiet():
    return {**reply(''), 'response_kind': 'quiet'}


def act(kind, **fields):
    return {**reply(''), 'action': {'kind': kind, **fields}}


def web(answer, url):
    return {'answer': answer, 'url': url}


class Hang:
    """A scripted provider row whose request never returns (a future nobody resolves); the turn is cancelled at teardown."""


def hang():
    return Hang()


def _stream(output, payload):
    estimate = len(json.dumps(payload.get('input', [])))//4
    event = {'type': 'response.completed', 'response': {'output': output, 'usage': {
        'input_tokens': estimate, 'output_tokens': 40, 'input_tokens_details': {'cached_tokens': 0},
        'output_tokens_details': {'reasoning_tokens': 0}}}}
    return httpx.Response(200, text='data: '+json.dumps(event)+'\n\n',
                          headers={'content-type': 'text/event-stream'})


class ModelTransport(httpx.AsyncBaseTransport):
    """Records every provider request; answers from a script or forwards to a live transport."""

    replay = None  # Set by Replay; receives checkpoints and the request-body sink.

    def __init__(self, steps, script=None, live=None, max_calls=None):
        self.steps, self.live, self.max_calls = steps, live, max_calls
        self.script = {kind: list(rows) for kind, rows in (script or {}).items()}
        self.calls, self.refusal = 0, None

    async def handle_async_request(self, request):
        self.replay.checkpoint('provider')
        body = await request.aread()
        payload = json.loads(body or b'{}')
        on_claude = claude.is_claude(request)
        kind = claude.classify(payload) if on_claude else classify(request, payload)
        if self.max_calls is not None and self.calls >= self.max_calls:
            raise BudgetExhausted('replay model budget exhausted', request=request)
        self.replay.record('provider', body)  # After the budget fence: an over-budget request goes nowhere.
        self.calls += 1
        self.replay.current().model.append({**manifest(claude.as_plan(payload), kind), 'provider': 'claude'} if on_claude
                                    else manifest(payload, kind))
        if on_claude and self.live is not None:
            self.refusal = UnscriptedCall('a live replay never calls Claude')
            raise self.refusal
        if self.live is not None:
            return await self.live.handle_async_request(request)
        rows = self.script.get(kind) or []
        if not rows or (on_claude and kind == 'web'):  # Claude's web search has no scripted format: refuse it.
            # Kept as well as raised: Fri treats any Claude failure as a failed reply, which would hide it.
            self.refusal = UnscriptedCall(f'unscripted {kind} model call in step {self.replay.current().label!r}')
            raise self.refusal
        row = rows.pop(0)
        if isinstance(row, Hang):
            await asyncio.get_running_loop().create_future()
        self.last_payload = payload  # Lets a scripted callable assert what the model was shown.
        if callable(row):  # A scripted response may change the world mid-turn, e.g. an erasure.
            row = row(self.replay)
        if on_claude:
            return claude.response(row, payload)
        if kind == 'web':
            return _stream([{'id': 'ws_1', 'type': 'web_search_call', 'status': 'completed'},
                            {'id': 'msg_1', 'type': 'message', 'content': [{
                                'type': 'output_text', 'text': row['answer'],
                                'annotations': [{'type': 'url_citation', 'url': row['url']}]}]}], payload)
        return _stream([{'type': 'message', 'content': [{'type': 'output_text', 'text': json.dumps(row)}]}],
                       payload)

    def unused(self):
        return {kind: len(rows) for kind, rows in self.script.items() if rows}


class _Response:
    def __init__(self, response):
        self.status, self._response = response.status_code, response

    async def json(self):
        try:
            return self._response.json()
        except ValueError:
            raise aiohttp.ClientError('non-JSON controller response') from None  # aiohttp's mapping


class ControllerSession:
    """aiohttp-shaped adapter: Fri.api's real headers and error mapping run unchanged."""

    def __init__(self, client, steps, replay):
        self.client, self.steps, self.replay = client, steps, replay

    @contextlib.asynccontextmanager
    async def _exchange(self, method, url, payload, headers):
        path = url.removeprefix(BASE)
        self.replay.checkpoint('controller')
        self.replay.record('controller', json.dumps({'method': method, 'path': path, 'json': payload}, sort_keys=True, ensure_ascii=False))
        response = self.client.request(method, path, json=payload, headers=headers)
        call = Call(method, path, response.status_code, sorted(payload or {}))
        body = response.json() if response.headers.get('content-type', '').startswith('application/json') else {}
        if path in ADMISSION and isinstance(body, dict):
            call.allowed = body.get('allowed')
        if path == '/chat/turn' and payload and response.status_code >= 400:
            call.rejected = True
        elif path == '/chat/turn' and payload:
            call.saved = {'model': payload.get('model') or '', 'clarification': payload.get('clarification'),
                          'retained': self._retained(payload)}
        if path == '/chat/usage/report' and payload:
            call.tokens = dict(payload.get('counters') or {})  # A copy: the caller may reuse its dict.
            call.inference = payload.get('status') or 'unknown'
        self.replay.current().controller.append(call)
        yield _Response(response)

    def request(self, method, url, *, json=None, headers=None):
        return self._exchange(method, url, json, headers)

    def _retained(self, payload):
        """Read back what the controller actually kept for this source event (None if nothing)."""
        try:
            turns = self.client.app.state.store.chat_context(
                payload['guild_id'], payload['conversation_id'], payload['user_id'])['turns']
        except (KeyError, ValueError):
            return None
        source = (payload.get('source') or {}).get('id')
        turn = next((t for t in reversed(turns) if source and (t.get('source') or {}).get('id') == source), None)
        return {'reply': turn['reply'], 'response_kind': turn.get('response_kind', 'reply')} if turn else None

    async def close(self):
        pass


class Overwrites:
    """A channel's permission overwrites as Discord reports them: one per denied role or member, read live."""

    def __init__(self, world, cid, frozen=None):
        self.world, self.cid, self.frozen = world, cid, frozen

    def values(self):
        self.world.replay.mark('permission', self.cid, None)
        denied = self.frozen if self.frozen is not None and self.cid not in self.world.channels else self.world.denied
        return [discord.PermissionOverwrite(view_channel=False, read_message_history=False)
                for cid, _ in denied if cid == self.cid]


class Reaction:
    """One emoji on a message: who added it; `me` is Fri's own."""

    def __init__(self, world, item, emoji):
        self.world, self.item, self.emoji, self.who = world, item, emoji, []

    me = property(lambda self: FRI in self.who)
    count = property(lambda self: len(self.who))

    async def users(self, *, limit=None, after=None, type=None):
        """Who reacted, by user id as Discord lists them; `after` is a user to start behind. Like any read it needs
        access, and the message may be gone at its checkpoint."""
        self.world.replay.checkpoint('discord.fetch')
        self.world.replay.record_json('discord', {'emoji': self.emoji, 'reactors': self.item.id})
        self.world.readable(self.item.channel.id)
        if self.item.id not in self.world.rows:
            raise message_gone()
        if type not in (None, discord.ReactionType.normal):  # Every reaction in the fake is a normal one.
            return
        for user in sorted(user for user in self.who if after is None or user > after.id)[:limit]:
            yield SimpleNamespace(id=user, bot=user == FRI, name=self.world.names.get(user, str(user)),
                                  display_name=self.world.names.get(user, f'member {user}'))


def http_error(status, reason, text):
    return SimpleNamespace(status=status, reason=reason), text


def message_gone():
    """Discord's 404 for a message that doesn't exist, with its error code (Fri tells it from other 404s by it)."""
    return discord.NotFound(*http_error(404, 'Not Found', {'code': 10008, 'message': 'Unknown Message'}))


class World:
    """Fake Discord guild, channels, members and messages with virtual-clock snowflakes.

    Writes: pin, unpin, edit, delete, reactions and threads act on the stored messages. A write by Fri calls
    checkpoint(kind) and records its payload in the `discord` sink before it takes effect; a member's own action
    (`act`) is not Fri's output, so it does neither. Both check the actor's permissions (a Forbidden otherwise).
    FailNextWrite makes Fri's next write end in an HTTPException, with the effect applied or not."""

    def __init__(self, fri, clock, steps, replay, names=NAMES, channels=CHANNELS, dms=None):
        self.fri, self.clock, self.steps, self.replay, self.names, self.dms = fri, clock, steps, replay, names, dms or {}
        self.rows, self.labels, self.channels, self.denied = {}, {}, {}, set()
        self.perms = {}  # (channel, member) -> {flag: bool} set by SetPermission, over the default of all
        self.pinned = {}  # message id -> pin order; the newest pin is listed first
        self.pinned_at = {}  # message id -> when it was pinned (virtual time)
        self.thread_labels = {}  # thread id -> transcript label, `<parent label>/thread<n>`
        self.threads = {}  # starter message id -> thread id
        self.edits_stick = False  # Scenario.edits_stick: Fri's own edits change the stored message
        self.gone = {}  # deleted messages by id
        self.refusals = []  # (error, kind, actor) for a member action Discord refused
        self.ambiguous = None  # 'applied' | 'not_applied': how Fri's next write fails
        self.fail_next_delivery = self.hang_next_delivery = False
        self.last_id = 0
        self.guild = SimpleNamespace(id=GUILD, me=fri.user, unavailable=False, filesize_limit=8 << 20)
        self.guild.default_role = SimpleNamespace(id=GUILD)  # Deny(channel, GUILD) restricts a channel.
        self.guild.fetch_channel = AsyncMock(side_effect=self.fetch_channel)
        self.guild.fetch_member = AsyncMock(side_effect=self.member)
        self.guild.fetch_roles = AsyncMock(side_effect=self.fetch_roles)
        for cid, name in channels.items():
            self.add_channel(cid, name)
        fri.get_channel = lambda cid: self.channels.get(cid)
        fri.get_guild = lambda gid: self.guild if gid == GUILD else None

    def readable(self, cid):
        """Fri's reads need view_channel and read_message_history (a thread's are its parent's), else Forbidden."""
        if cid not in self.channels:
            raise discord.NotFound(*http_error(404, 'Not Found', 'Unknown Channel'))
        perms = self.permissions(cid, FRI)
        if not (perms.view_channel and perms.read_message_history):
            raise discord.Forbidden(*http_error(403, 'Forbidden', 'Missing Access'))

    async def fetch_channel(self, cid):
        self.replay.checkpoint('discord.fetch')
        if cid not in self.channels:  # Deleted since: Discord answers Unknown Channel.
            raise discord.NotFound(SimpleNamespace(status=404, reason='Not Found'), 'Unknown Channel')
        channel = self.channels[cid]
        fetched = copy.copy(channel)
        denied = {(channel_id, member) for channel_id, member in self.denied if channel_id == cid}
        overrides = {key: flags.copy() for key, flags in self.perms.items() if key[0] == cid}
        fetched.overwrites = Overwrites(self, cid, denied)

        def permissions_for(member):
            self.replay.mark('permission', cid, getattr(member, 'id', None))
            return self.permissions(cid, getattr(member, 'id', None), fetched=fetched, frozen=(denied, overrides))
        fetched.permissions_for = permissions_for
        return fetched

    async def fetch_roles(self):
        self.replay.checkpoint('discord.fetch')
        return []

    async def member(self, user):
        self.replay.checkpoint('discord.fetch')
        return SimpleNamespace(id=user, bot=user == FRI, roles=[], display_name=self.names.get(user, f'member {user}'))

    def add_channel(self, cid, name):
        world = self

        @contextlib.asynccontextmanager
        async def typing():
            yield

        async def history(*, limit=100, before=None, after=None, oldest_first=None, around=None):
            world.replay.checkpoint('discord.fetch')
            world.readable(cid)
            world.replay.mark('history', cid)  # The listing below is the snapshot a later check compares with.
            items = [m for m in world.rows.values() if m.channel.id == cid]
            if before is not None:
                items = [m for m in items if m.id < getattr(before, 'id', before)]
            if isinstance(after, dt.datetime):
                items = [m for m in items if m.created_at > after]
            elif after is not None:
                items = [m for m in items if m.id > after.id]
            oldest = oldest_first if oldest_first is not None else after is not None
            for item in sorted(items, key=lambda m: m.id, reverse=not oldest)[:limit]:
                yield item

        async def fetch_message(mid):
            world.replay.checkpoint('discord.fetch')
            world.readable(cid)
            if mid not in world.rows or world.rows[mid].channel.id != cid:
                raise message_gone()
            return world.rows[mid]

        def permissions_for(member):
            world.replay.mark('permission', cid, getattr(member, 'id', None))
            return world.permissions(cid, getattr(member, 'id', None), fetched=channel)

        async def pins(*, limit=50, before=None, oldest_first=False):
            """Pinned messages, newest pin first; `before` is a time or snowflake the pin must precede."""
            world.replay.checkpoint('discord.fetch')
            world.replay.record_json('discord', {'pins': cid, 'limit': limit})
            world.readable(cid)
            cut = before if isinstance(before, dt.datetime) or before is None else discord.utils.snowflake_time(before.id)
            if cut is not None and cut.tzinfo is None:
                cut = cut.astimezone()  # A naive time is local time, as in discord.py.
            order = sorted((m for m in world.pinned if m in world.rows and world.rows[m].channel.id == cid
                            and (cut is None or world.pinned_at[m] < cut)), key=world.pinned.get, reverse=True)[:limit]
            for mid in reversed(order) if oldest_first else order:  # The newest page, then turned round, as discord.py does.
                yield world.rows[mid]

        attributes = dict(id=cid, guild=self.guild, parent_id=None, nsfw=False, is_nsfw=lambda: False,
                          name=name, typing=typing, history=history, permissions_for=permissions_for,
                          overwrites=Overwrites(world, cid), threads=[])
        if cid in self.dms:  # A DMChannel subclass, as Fri's isinstance checks need; no guild, one recipient.
            attributes.pop('guild')
            attributes['recipient'] = SimpleNamespace(
                id=self.dms[cid], display_name=self.names.get(self.dms[cid], ''), bot=False)
            data = {key: value for key, value in attributes.items() if not callable(value)}  # Override properties.
            kind = type('FakeDM', (discord.DMChannel,), {**data, 'guild': None})
            channel = kind.__new__(kind)
            for key, value in attributes.items():
                if callable(value):
                    setattr(channel, key, value)
        else:
            channel = TextChannel(**attributes)
        async def send(content=None, **kwargs):
            return await world._sent(None, channel, content, kwargs)

        channel.fetch_message = fetch_message
        channel.pins = pins
        channel.create_thread = AsyncMock(
            side_effect=lambda *, name, message=None, type=None, **kw: self.create_thread(
                FRI, channel, name, message and message.id, type))
        channel.send = AsyncMock(side_effect=send)
        self.channels[cid] = channel
        return channel

    def message(self, user, text, channel, *, reference=None, label='', mid=None, edited_at=None):
        if mid is None:
            mid = self.snowflake()
        author = SimpleNamespace(id=user, display_name=self.names.get(user, f'member {user}'), bot=user == FRI,
                                 name=self.names.get(user, str(user)))
        target = self.rows.get(self.resolve(reference))
        item = Mock(spec=discord.Message, id=mid, content=text, channel=self.channels[channel],
                    guild=self.channels[channel].guild, author=author, webhook_id=None, attachments=[], embeds=[],
                    stickers=[], reactions=[], edited_at=edited_at, pinned=False, created_at=discord.utils.snowflake_time(mid),
                    mentions=[self.fri.user] if f'<@{FRI}>' in text or f'<@!{FRI}>' in text else [],
                    jump_url=f'https://discord.com/channels/{GUILD}/{channel}/{mid}',
                    reference=SimpleNamespace(message_id=target.id, channel_id=channel, resolved=target)
                    if target else None)
        async def respond(content=None, **kwargs):
            return await self._sent(item, item.channel, content, kwargs)

        async def reaction(emoji):
            return await self._reacted(item, emoji)

        item.reply = AsyncMock(side_effect=respond)
        item.add_reaction = AsyncMock(side_effect=reaction)
        item.remove_reaction = AsyncMock(side_effect=lambda emoji, member: self.react(FRI, mid, emoji, remove=member.id))
        item.edit = AsyncMock(side_effect=lambda **kwargs: self.edit(FRI, mid, kwargs, handle=item))
        item.delete = AsyncMock(side_effect=lambda **kwargs: self.delete(FRI, mid))
        item.pin = AsyncMock(side_effect=lambda **kwargs: self.pin(FRI, mid))
        item.unpin = AsyncMock(side_effect=lambda **kwargs: self.pin(FRI, mid, pinned=False))
        item.create_thread = AsyncMock(side_effect=lambda *, name, **kwargs: self.create_thread(FRI, item.channel, name, mid))
        self.rows[mid] = item
        if label:
            self.labels[label] = mid
        return item

    def snowflake(self):
        mid = max(discord.utils.time_snowflake(dt.datetime.fromtimestamp(self.clock.now, dt.timezone.utc)), self.last_id+1)
        self.last_id = mid
        return mid

    def resolve(self, reference):
        """The id of the message a scenario names: a Say label, or '@step' for Fri's reply delivered in that step."""
        if not reference:
            return None
        if reference.startswith('@'):
            step = next((s for s in self.steps if s.label == reference[1:]), None)
            # The message that was stored, whether or not its delivery was marked failed (an ambiguous failure).
            stored = [d.message_id for d in step.deliveries if d.kind == 'reply' and d.message_id] if step else []
            if not stored:
                raise ValueError(f'{reference!r} names no stored reply')
            return stored[0]
        return self.labels.get(reference)

    def item(self, mid):
        """A message as last stored, deleted ones included (their channel and author stay readable)."""
        return self.rows.get(mid) or self.gone[mid]

    def permissions(self, cid, member, *, fetched=None, frozen=None):
        """Everything, unless the channel (or a thread's parent) is denied to the member; SetPermission flags apply last."""
        chain = []
        frozen_id = fetched.id if fetched is not None and fetched.id not in self.channels else None
        while cid is not None:
            if cid in chain:
                raise ValueError('a channel is its own ancestor')
            chain.append(cid)
            channel = self.channels.get(cid)
            if channel is None and fetched is not None and fetched.id == cid:
                channel = fetched
            if channel is None:
                raise discord.NotFound(*http_error(404, 'Not Found', 'Unknown Channel'))
            cid = channel.parent_id
        def inputs(c):
            return frozen if c == frozen_id and frozen is not None else (self.denied, self.perms)
        perms = discord.Permissions.none() if any((c, member) in inputs(c)[0] for c in chain) else discord.Permissions.all()
        for c in reversed(chain):
            perms.update(**inputs(c)[1].get((c, member), {}))
        return perms

    def _cross(self, kind, actor, payload):
        """Fri's boundary: the checkpoint (an Injector may act first), then the payload as sink bytes."""
        if actor == FRI:
            self.replay.checkpoint(kind)
            self.replay.record_json('discord', payload)

    def _settle(self, actor, channel, flags, apply, *, mid=None, own=None, delivery=None, check=None):
        """One permission model. Refuse without view_channel, then without every flag in `flags` (None: only the
        author may); the author of `own` needs no flag. A missing `mid` is NotFound, and `check` raises the 400s of
        invalid input, all before the armed ambiguous failure is spent: only a write that reaches the effect spends it.
        Fri's ambiguous failure applies the effect or not, then raises. A Delivery is marked failed on any refusal."""
        try:
            if channel.id not in self.channels:
                raise discord.NotFound(*http_error(404, 'Not Found', 'Unknown Channel'))
            perms = self.permissions(channel.id, actor)
            if not perms.view_channel or (actor != own and (flags is None or not all(getattr(perms, f) for f in flags))):
                raise discord.Forbidden(*http_error(403, 'Forbidden', 'Missing Permissions'))
            if mid is not None and mid not in self.rows:
                raise message_gone()
            if check:
                check()
            if delivery and delivery.kind == 'reply' and self.fail_next_delivery:  # Only once the target and access held.
                self.fail_next_delivery = False
                raise discord.HTTPException(SimpleNamespace(status=503, reason='synthetic'), 'synthetic delivery failure')
            mode, self.ambiguous = (self.ambiguous, None) if actor == FRI else (None, self.ambiguous)
            result = None if mode == 'not_applied' else apply()
            if mode:
                raise discord.HTTPException(*http_error(503, 'synthetic', 'synthetic ambiguous failure'))
            return result
        except discord.HTTPException:
            if delivery:
                delivery.failed = True
            raise

    def pin(self, actor, mid, pinned=True):
        item = self.item(mid)
        self._cross('discord.pin' if pinned else 'discord.unpin', actor, {'pin' if pinned else 'unpin': mid})

        def full():  # Discord's cap is 250 pins in a channel.
            if pinned and mid not in self.pinned and sum(
                    self.rows[m].channel is item.channel for m in self.pinned if m in self.rows) >= 250:
                raise discord.HTTPException(*http_error(400, 'Bad Request', 'Maximum number of pins reached (250)'))

        def apply():
            item.pinned = pinned
            self.pinned.pop(mid, None)
            self.pinned_at.pop(mid, None)
            if pinned:
                self.pinned[mid] = max(self.pinned.values(), default=0)+1
                self.pinned_at[mid] = dt.datetime.fromtimestamp(self.clock.now, dt.timezone.utc)
        return self._settle(actor, item.channel, ('pin_messages',), apply, mid=mid, check=full)

    def edit(self, actor, mid, kwargs, *, handle=None):
        if (handle is not None and mid not in self.rows and mid not in self.gone
                and handle.channel.id not in self.channels):
            self._cross('discord.edit', actor, {'edit': mid, **kwargs})
            raise discord.NotFound(*http_error(404, 'Not Found', 'Unknown Channel'))
        item = self.item(mid)
        self._cross('discord.edit', actor, {'edit': mid, **kwargs})

        def apply():
            stored = actor != FRI or self.edits_stick  # Fri's edits stayed stale before: older scenarios keep that
            edited = item if stored else copy.copy(item)  # The receipt shows the edit whether or not the World keeps it.
            if kwargs.get('content') is not None:
                edited.content = kwargs['content']
            edited.edited_at = dt.datetime.fromtimestamp(self.clock.now, dt.timezone.utc)
            return edited
        return self._settle(actor, item.channel, None, apply, mid=mid, own=item.author.id)

    def delete(self, actor, mid):
        item = self.item(mid)
        self._cross('discord.delete', actor, {'delete': mid})

        def apply():
            self.gone[mid] = self.rows.pop(mid)
            self.pinned.pop(mid, None)
            self.pinned_at.pop(mid, None)
        return self._settle(actor, item.channel, ('manage_messages',), apply, mid=mid, own=item.author.id)

    def react(self, actor, mid, emoji, remove=None):
        """Add the emoji as `actor`; remove=<member id> removes that member's instead (others' needs manage_messages)."""
        item = self.item(mid)
        kind = 'discord.unreaction' if remove else 'discord.reaction'
        self._cross(kind, actor, {'unreact': mid, 'emoji': emoji, 'user': remove} if remove else
                    {'react': mid, 'emoji': emoji})
        delivery = None
        if actor == FRI and not remove:
            delivery = Delivery('reaction', item.channel.id, mid, emoji)
            self.replay.current().deliveries.append(delivery)

        def apply():
            reaction = next((r for r in item.reactions if r.emoji == emoji), None)
            if remove:
                if reaction and remove in reaction.who:
                    reaction.who.remove(remove)
                    item.reactions[:] = [r for r in item.reactions if r.who]
            else:
                if reaction is None:
                    item.reactions.append(reaction := Reaction(self, item, emoji))
                if actor not in reaction.who:
                    reaction.who.append(actor)
        return self._settle(actor, item.channel, ('manage_messages',) if remove else ('add_reactions', 'read_message_history'),
                            apply, mid=mid, own=remove or None, delivery=delivery)

    def create_thread(self, actor, channel, name, mid=None, kind=None):
        """A thread under `channel`. From a message (in that channel, not itself in a thread) it is public and its id is
        the message's; with no message it is private unless `kind` says public (discord.py 2.7.1's default), with a new
        snowflake. It lists in the parent's `.threads` and gets a transcript label."""
        self._cross('discord.thread', actor, {'thread': channel.id, 'message': mid, 'name': name})
        private = mid is None and kind is not discord.ChannelType.public_thread

        def check():
            if channel.parent_id is not None:
                raise discord.HTTPException(*http_error(400, 'Bad Request', 'Cannot execute action on this channel type'))
            if mid is not None and self.item(mid).channel is not channel:
                raise message_gone()
            if not 0 < len(name) <= 100:
                raise discord.HTTPException(*http_error(400, 'Bad Request', 'Invalid thread name'))
            if mid in self.threads:
                raise discord.HTTPException(*http_error(400, 'Bad Request', 'A thread already exists for this message'))

        def apply():
            tid = mid or self.snowflake()
            thread = self.add_channel(tid, name)
            thread.parent_id, thread.owner_id = channel.id, actor
            thread.type = discord.ChannelType.private_thread if private else discord.ChannelType.public_thread
            channel.threads.append(thread)
            self.thread_labels[tid] = f'{channel.name}/thread{len(channel.threads)}'
            if mid:
                self.threads[mid] = tid
            return thread
        return self._settle(actor, channel, ('create_private_threads' if private else 'create_public_threads',), apply,
                            mid=mid, check=check)

    def act(self, step):
        """A scenario step: a member's own Discord action, or the next-write failure. A refusal is noted, not raised."""
        if isinstance(step, SetPermission):
            if getattr(self.channels.get(step.channel), 'parent_id', None) is not None:
                raise ValueError('a thread has no permission overwrites of its own: set them on its parent channel')
            bad = set(step.flags)-set(discord.Permissions.VALID_FLAGS)
            if bad:
                raise ValueError(f'not Discord permission flags: {sorted(bad)}')
            self.perms.setdefault((step.channel, step.actor), {}).update(step.flags)
        elif isinstance(step, FailNextWrite):
            self.ambiguous = 'applied' if step.applied else 'not_applied'
        else:
            mid = self.resolve(step.target)
            if mid is None:
                raise ValueError(f'{type(step).__name__} names no message: {step.target!r}')
            try:
                if isinstance(step, Pin):
                    self.pin(step.actor, mid, not step.unpin)
                elif isinstance(step, Edit):
                    self.edit(step.actor, mid, {'content': step.text})
                elif isinstance(step, Delete):
                    self.delete(step.actor, mid)
                else:
                    self.react(step.actor, mid, step.emoji, step.actor if step.remove else None)
            except discord.HTTPException as exc:
                self.refusals.append((type(exc).__name__, type(step).__name__, step.actor))

    async def _sent(self, target, channel, content, kwargs):
        self._cross('discord.send', FRI, {'send': channel.id, 'reply_to': target.id if target else None,
                                          'content': content, **kwargs})
        delivery = Delivery('reply', channel.id, target.id if target else 0, content or '',
                            view=kwargs.get('view') is not None)
        self.replay.current().deliveries.append(delivery)
        if self.hang_next_delivery:  # The payload left Fri; Discord never answers.
            self.hang_next_delivery = False
            await asyncio.get_running_loop().create_future()
        if channel.id not in self.channels:  # The channel was deleted: Discord refuses the send.
            delivery.failed = True
            raise discord.NotFound(SimpleNamespace(status=404, reason='Not Found'), 'Unknown Channel')
        def apply():
            sent = self.message(FRI, content or '', channel.id, reference=None)
            delivery.message_id = sent.id
            return sent
        flags = ('send_messages_in_threads' if channel.parent_id else 'send_messages',) + (
            ('read_message_history',) if target else ())
        return self._settle(FRI, channel, flags, apply, mid=target.id if target else None, delivery=delivery)

    async def _reacted(self, target, emoji):
        return self.react(FRI, target.id, emoji)


@dataclass
class Say:
    actor: int
    text: str
    channel: int = CONFIGURED
    label: str = ''
    reply_to: str = ''
    canary: bool = False  # Append a unique invented token, tracked by Replay.canaries and leaks().
    wait: bool = True  # False: dispatch the handler as a task and move on (it is cancelled at teardown if still running).


@dataclass
class Wait:
    seconds: float


@dataclass
class FailNextDelivery:
    pass


@dataclass
class HangNextDelivery:
    """The next Discord send leaves Fri and never completes."""


@dataclass
class Pump:
    """Let the loop run `steps` more scheduler steps (tasks resume as they would), however many tasks are pending."""
    steps: int


@dataclass
class Settle:
    """After the last step: advance the virtual clock and let queued work (withdrawal queues, usage reports) run."""
    seconds: float = 120
    steps: int = 50


@dataclass
class Deny:
    """Remove a member's permissions in one channel (fresh fetches observe it)."""
    channel: int
    actor: int


@dataclass
class Pin:
    """A member pins (or, with unpin, unpins) a message: a Say label or '@step'."""
    actor: int
    target: str
    unpin: bool = False


@dataclass
class Edit:
    actor: int
    target: str
    text: str


@dataclass
class Delete:
    actor: int
    target: str


@dataclass
class React:
    actor: int
    target: str
    emoji: str
    remove: bool = False


@dataclass
class SetPermission:
    """Set Discord permission flags (name: bool) for a member in a channel; Fri's own (FRI) work the same way."""
    channel: int
    actor: int
    flags: dict


@dataclass
class FailNextWrite:
    """Fri's next pin, unpin, edit, delete, reaction, thread or send ends in an HTTPException: the effect applied or not."""
    applied: bool


@dataclass
class Inspect:
    """Record fn(replay) mid-run, inside the virtual clock, for checks to read later. An awaitable result is awaited."""
    label: str
    fn: object


@dataclass
class Check:
    name: str
    test: object
    scripted_only: bool = False
    known_gap: str = ''


@dataclass
class Scenario:
    name: str
    description: str
    steps: list
    script: dict = field(default_factory=dict)
    checks: list = field(default_factory=list)
    expected_rejections: list = field(default_factory=list)  # Controller paths allowed to return 4xx.
    names: dict | None = None  # {actor id: invented display name}; default NAMES.
    channels: dict | None = None  # {channel id: name}; default CHANNELS.
    edits_stick: bool = False  # Fri's own edits change what later reads see (off: older scenarios' bytes stay as they were).
    dms: dict | None = None  # {channel id: recipient actor id}: those channels are DMs (also list them in channels).
    claude: bool = False  # Claude answers from the script (scripted runs). Off: Claude has no key and fails over.
    max_sleeps: int = MAX_SLEEPS  # Virtual sleeps one run may make before it crashes with VirtualClockCap.


class Replay:
    """One scenario run. Exposes the trace plus the synthetic controller store for checks."""

    def __init__(self, scenario, root, *, live=None, subscription=None, max_calls=None, chat_model=None,
                 injector=None, start=START):
        """live: a transport instance, or a zero-argument factory (e.g. httpx.AsyncHTTPTransport).

        A factory's transport is created and closed inside this run's event loop, so pooled
        connections never outlive it. Prefer a factory when running several scenarios.
        """
        self.scenario, self.root, self.chat_model, self.live = scenario, Path(root), chat_model, live
        self.steps = [Step(0, 'setup', None, None)]
        # Work after cancel_at lands here: asyncio's order isn't fixed, so it stays out of the transcript but in report().
        self.cancellation = Step(-1, 'cancellation', None, None)
        self.transport = ModelTransport(self.steps, None if live else scenario.script, None, max_calls)
        self.transport.replay = self
        if subscription is not None and not live:
            raise ValueError('a scripted run uses the synthetic subscription; pass subscription= only with live=')
        self.subscription = subscription or SimpleNamespace(access_token=lambda: 'synthetic-plan-token')
        self.mode = 'live' if live else 'scripted'
        self.inspections = {}
        self.start = start
        self.sched = Scheduler(self, injector)
        self.canaries = {}  # step label -> token appended by Say(canary=True)
        self.streams = {'provider': [], 'controller': [], 'discord': []}  # The exact sinks.
        self.born = {}  # step label -> (scheduler steps, checkpoints) when its message first existed
        self.marks = []  # (log position, name, *info) of the counted run: see mark()
        self.turns = []  # Tasks of Say(wait=False) dispatches
        self.final = None  # rows and files as they stood when the run ended
        self.sleeps = 0  # Virtual sleeps so far, teardown included.

    async def settle(self):
        """Teardown, with capture on, in two phases.

        Settling (counted, an injection target: background work after a reply is where a withdrawn message could
        still go out): run until no other task is left, one loop iteration per tick and at most SETTLE_TICKS, so a
        polling loop runs the same number of times in every run. Real time passes only while every other task waits
        on something outside the loop (a thread, a real timer), up to SETTLE seconds.

        Cancellation (from sched.cancel_at: not counted, not an injection target, in no particular order): cancel what
        is left and close async generators with asyncio's own shutdown, until nothing is left. Sink writes are still
        recorded. Work that doesn't finish within SETTLE, or keeps starting for SETTLE_ROUNDS, fails the run."""
        loop = asyncio.get_running_loop()

        async def tick(delay):
            done = loop.create_future()
            loop.call_later(delay, done.set_result, None) if delay else loop.call_soon(done.set_result, None)
            await done

        def progress():  # Steps resumed by other tasks: this task's own ticks are not counted.
            return len(self.sched.sequence)

        def others():
            return [t for t in asyncio.all_tasks() if t is not asyncio.current_task()]

        self.sched.uncounted.add('Replay._run')
        ticks = 0
        while ticks < SETTLE_TICKS and others():
            before, started = progress(), time.monotonic()
            await tick(0)
            while progress() == before and time.monotonic() - started < SETTLE:
                await tick(0.001)
            ticks = ticks + 1 if progress() != before else SETTLE_TICKS
        if untracked := [t for t in others() if t not in self.sched.created]:
            # asyncio.Task(...) bypasses the counting factory: its steps were never counted.
            self.sched.error = self.sched.error or RuntimeError(
                f'{len(untracked)} task(s) were created without the loop\'s task factory')
        self.sched.cancelling()
        # A generator first iterated from here on (for example by another one's cleanup) is closed in a later round,
        # under the same limit; otherwise the runner's own unbounded shutdown would close it after capture.
        hooks, opened = sys.get_asyncgen_hooks(), weakref.WeakSet()
        sys.set_asyncgen_hooks(lambda agen: (opened.add(agen), hooks.firstiter(agen)), hooks.finalizer)
        try:
            for _ in range(SETTLE_ROUNDS):
                pending = others()
                for task in pending:
                    task.cancel()
                try:  # Generators' finally blocks can send too; they run while capture is on.
                    await asyncio.wait_for(asyncio.gather(*pending, return_exceptions=True), SETTLE)
                    if others():  # tasks spawned by cleanup first, so no generator is mid-step when shutdown closes it
                        continue
                    await asyncio.wait_for(loop.shutdown_asyncgens(), SETTLE)
                except TimeoutError:
                    self.sched.error = self.sched.error or RuntimeError(
                        'teardown did not finish within the settle limit (a task or async generator cleanup kept '
                        'waiting)')
                    return
                if not others() and all(agen.ag_frame is None for agen in opened):  # ag_frame: None once closed
                    return
        finally:
            sys.set_asyncgen_hooks(*hooks)
        self.sched.error = self.sched.error or RuntimeError(
            'tasks kept starting at teardown; capture cannot end while work can still reach a sink')

    def current(self):
        """The step every summary is written to: the last step, or `cancellation` from cancel_at on. Every write to a
        step goes through here."""
        return self.steps[-1] if self.sched.cancel_at is None else self.cancellation

    def ordered(self):
        """What two runs of a scenario must agree on: the log and every exact-sink item before cancellation began."""
        cut = len(self.sched.log) if self.sched.cancel_at is None else self.sched.cancel_at
        return self.sched.log[:cut], {sink: [item for item in items if item[0] < cut]
                                      for sink, items in self.streams.items()}

    def mark(self, name, *info):
        """A named point of the counted run, kept as its place in the event log (what a later event's position is compared
        with): the checks the withdrawal windows are measured from. Nothing is logged, so no position moves."""
        if not self.sched.paused and self.sched.cancel_at is None:
            self.marks.append((len(self.sched.log), name, *info))

    def checkpoint(self, kind):
        """Called by every fake I/O boundary; a pending Injector fires here."""
        if self.sched.checkpoint(kind):
            self.current().checkpoints[kind] += 1

    def record_json(self, sink, value):
        """record() of a Discord payload. A payload the recorder can't serialize fails the run even when it was sent
        from background work that swallows the error."""
        try:
            data = json.dumps(value, default=plain, sort_keys=True, ensure_ascii=False)
        except TypeError as exc:
            self.sched.error = self.sched.error or exc
            raise
        self.record(sink, data)

    def record(self, sink, data):
        """Append a sink write to the run's event log. An injected action's own writes are kept too: they come
        after the injection, so a withdrawal path that sends a canary is a leak like any other."""
        if (position := self.sched.sink(sink)) is not None:
            self.streams[sink].append((position, data))
        else:  # Work the teardown couldn't see (a callback chain) reached a sink after capture ended.
            self.sched.error = self.sched.error or RuntimeError(f'a {sink} write after capture ended')

    def state_files(self):
        return dump_files(self.root/'data') + dump_files(self.root/'config')

    def snapshot(self):
        position, db = self.sched.events, self.root/'controller.sqlite3'
        return {'rows': [(position, dump_rows(db))] if db.exists() else [],
                'files': [(position, self.state_files())]}

    def sinks(self):
        """{sink: [(position, data)]}: the exact sinks as recorded at the boundary (position = index in sched.log), plus
        `rows` and `files`, the final snapshot of what the run retained (one past the last log entry)."""
        return {**self.streams, **(self.final or self.snapshot())}

    def leaks(self, canaries, after=None):
        """[(sink, position)] for each item holding a canary. after='injection' keeps what was logged after the
        injection's own entry (the action's writes included); a number keeps positions greater than it."""
        if after == 'injection':
            if self.sched.injected_at is None:
                raise RuntimeError('no injection fired in this run')
            after = self.sched.injected_at
        return find(self.sinks(), canaries, after)

    def crossings(self, canaries, after=None):
        """leaks() at the exact sinks only (provider, controller, discord): a canary that crossed a boundary. A rows or
        files hit is a snapshot of state, not a crossing; use leaks() for both."""
        return [(sink, position) for sink, position in self.leaks(canaries, after) if sink in EXACT]

    def step(self, label):
        return next(step for step in self.steps if step.label == label)

    async def pump(self, steps):
        """Yield to the loop until `steps` more scheduler steps have run (this task's own resumptions count too)."""
        target = len(self.sched.sequence)+steps
        while len(self.sched.sequence) < target:
            await self.yield_loop(0)

    def pending(self):
        """Names of the tasks still running, for a liveness report."""
        return sorted(task.get_coro().__qualname__ for task in asyncio.all_tasks() if not task.done())

    def stored(self, user, channel=CONFIGURED):
        return self.store.chat_context(str(GUILD), f'public:{channel}', str(user))

    def retained(self, label):
        """Turns the controller still holds for one step's source event, independent of wording."""
        step, source = self.step(label), str(self.world.labels[label])
        return [turn for turn in self.stored(step.actor, step.channel)['turns']
                if (turn.get('source') or {}).get('id') == source]

    def run(self):
        real_time = time.time
        clock = Clock(self.start)
        thread = threading.get_ident()
        real_sleep = asyncio.sleep
        self._main_task = None
        cap = None
        # Subscription expiry and refresh bookkeeping persist to disk: keep them on real time.
        import fri.subscription
        subscription_time = types.ModuleType('time')
        subscription_time.__dict__.update(vars(time))
        subscription_time.time = real_time

        self.yield_loop = real_sleep

        async def sleep(delay, result=None):
            nonlocal cap
            if threading.get_ident() == thread:
                self.sleeps += 1
                if self.sleeps > self.scenario.max_sleeps:
                    error = VirtualClockCap(f'virtual clock cap: {self.sleeps} sleeps in one run of '
                                            f'{self.scenario.name!r}: a task never ends')
                    if cap is None:
                        cap = error
                        main = self._main_task
                        if main is not None and main is not asyncio.current_task():
                            main.cancel()  # A background task can hit the cap while the scenario waits elsewhere.
                    raise error
                self.checkpoint('sleep')
                clock.advance(delay)
                return await real_sleep(0, result)
            return await real_sleep(delay, result)

        environment = {'GENE_GUILD_ID': str(GUILD), 'GENE_OWNER_ID': str(OWNER),
                       'GENE_WORKSHOP_CHANNEL_ID': str(WORKSHOP), 'GENE_FRI_TOKEN': TOKEN,
                       'GENE_CONTROLLER_URL': BASE, 'FRI_DATA': str(self.root/'data'),
                       'FRI_CHATGPT_AUTH': str(self.root/'unused-session.json'), 'FRI_PRESENCE': 'invisible',
                       'GENE_BOT_ID': '0', 'FRI_CHAT_CHANNEL_ID': '0',
                       'XDG_CONFIG_HOME': str(self.root/'config'),
                       # No Claude key: a scripted run must never reach a real Claude client, and its requests
                       # must go through the recorded transport (Fri fails over to it without a key).
                       'FRI_ANTHROPIC_KEY_FILE': str(self.root/'no-claude-key')}
        with contextlib.ExitStack() as stack:
            from fri import discord_out
            from fri.kernel import discord_transport, sinks
            stack.enter_context(patch.object(discord_out, '_client', None))
            stack.enter_context(patch.object(discord_transport, '_client', None))
            for cache in (discord_transport._dm_members, discord_transport._thread_parents, discord_transport._thread_guilds):
                stack.enter_context(patch.dict(cache, {}, clear=True))
            stack.enter_context(patch.dict(sinks._transport, {'send': None}))
            # No provider or phone credential from the caller's environment reaches Fri (jpcall reads JPCALL_ and
            # TWILIO_ keys at start-up); clear=True restores the full environment afterwards.
            kept = {k: v for k, v in os.environ.items() if not CREDENTIAL_ENV.search(k)}
            stack.enter_context(patch.dict(os.environ, {**kept, **environment}, clear=True))
            stack.enter_context(patch.object(time, 'time', clock))
            # Randomness (Fri's receipts, component IDs and watch nonces, the controller's tokens, cooldown lengths and
            # SQLite randomblob() keys) comes from one counter, so two runs of a scenario give the same bytes at every
            # sink.
            ids = itertools.count(1)

            def token_bytes(n=None):
                # Hashed, so every byte varies (a job ID is a UUID's first 12 hex digits) and any length fits.
                return hashlib.shake_256(b'replay-id:%d' % next(ids)).digest(32 if n is None else n)

            def blob_length(n):  # SQLite's coercion of randomblob(N): NULL, junk and N < 1 give one byte.
                if isinstance(n, (str, bytes)):
                    match = re.match(r'[ \t\n\f\r\v]*[+-]?[0-9]+', n if isinstance(n, str) else n.decode('latin-1'))
                    n = int(match.group()) if match else 0
                return int(max(n or 0, 1)) if n == n else 1  # max() first: -inf and NaN have no int

            real_connect = sqlite3.connect

            def connect(*args, **kwargs):
                connection = real_connect(*args, **kwargs)
                connection.create_function('randomblob', 1, lambda n: token_bytes(blob_length(n)))
                return connection
            if self.mode == 'scripted':  # Never in a live run: predictable tokens there would be a real fault.
                stack.enter_context(patch.object(uuid, 'uuid4', lambda: uuid.UUID(bytes=token_bytes(16), version=4)))
                stack.enter_context(patch.object(secrets, 'token_bytes', token_bytes))
                stack.enter_context(patch.object(secrets, 'token_hex', lambda n=None: token_bytes(n).hex()))
                stack.enter_context(patch.object(secrets, 'token_urlsafe', lambda n=None: token_bytes(n).hex()))
                stack.enter_context(patch.object(secrets, 'randbits', lambda k: int.from_bytes(token_bytes(k//8+1)) >> (8-k % 8)))
                stack.enter_context(patch.object(random, 'SystemRandom', lambda *a: random.Random(token_bytes(16))))
                stack.enter_context(patch.object(sqlite3, 'connect', connect))
            # Fail closed: no replay reads a Claude credential or builds a real Claude client. A scripted run's
            # Claude requests go through the recorded transport via the stand-in SDK; a live one never tries Claude.
            key = 'scripted' if self.scenario.claude and self.mode == 'scripted' else None
            for module in (fri_chat, fri_agent_model, fri_panel):
                stack.enter_context(patch.object(module, 'claude_key', lambda: key))
            real_sdk = sys.modules.get('anthropic')  # patch.dict would also drop every module imported meanwhile.
            sys.modules['anthropic'] = claude
            stack.callback(lambda: sys.modules.__setitem__('anthropic', real_sdk) if real_sdk
                           else sys.modules.pop('anthropic', None))
            stack.enter_context(patch.object(claude, 'transport', self.transport))
            stack.enter_context(patch.object(asyncio, 'sleep', sleep))
            stack.enter_context(patch.object(fri.subscription, 'time', subscription_time))
            stack.enter_context(patch.object(Actions, 'execute', self._spy(Actions.execute)))
            stack.enter_context(patch.object(Bursts, 'add', self._marking(Bursts.add)))
            for item in clock_patches(clock):
                stack.enter_context(item)
            try:
                with asyncio.Runner() as runner:
                    self.sched.install(runner.get_loop())  # Before the main task exists, so it is counted too.
                    runner.run(self._run(clock))
            finally:
                self._main_task = None
                if cap is not None:  # Cleanup can fail after the cap; the cap still determines the crash reason.
                    raise cap
            self.sched.reraise()
            if self.transport.refusal:
                raise self.transport.refusal
            self.final = self.snapshot()
            self.results = self.evaluate()  # Store reads purge by TTL, so judge on the virtual clock.
            self.sched.reraise()  # A check that wrote to a sink after capture ended.
        return self

    def _marking(self, add):
        def registering(bursts, message, *args, **kwargs):  # The turn takes the message into its burst.
            self.mark('burst.add', message.id)
            return add(bursts, message, *args, **kwargs)
        return registering

    def _spy(self, execute):
        async def spy(actions, action):
            kind = action.get('kind') if isinstance(action, dict) else None
            try:
                receipt = await execute(actions, action)
            except (Exception, asyncio.CancelledError) as exc:  # The runner's timeout cancels the tool.
                self.current().actions.append({'kind': kind, 'outcome': type(exc).__name__})
                raise
            outcome = next((key for key in ('blocked', 'uncertain') if key in receipt), 'returned')
            self.current().actions.append({'kind': kind, 'outcome': outcome})
            return receipt
        return spy

    async def _run(self, clock):
        from fri.fri import Fri
        from fri.fri_agent import Agent
        self._main_task = asyncio.current_task()
        settings = Settings(self.root/'controller.sqlite3', str(GUILD), str(OWNER), 'runtime-'+'x'*32,
                            'worker-'+'x'*32, 'deploy-'+'x'*32, workshop_channel_id=str(WORKSHOP),
                            fri_token=TOKEN, agent_channels=f'{CONFIGURED},{GAMING}', web_search_enabled=True)
        self.client = TestClient(create_app(settings), raise_server_exceptions=False)
        self.store = self.client.app.state.store
        AgentStore(self.store, settings).update({'enabled': True}, 0, str(OWNER))
        if self.chat_model:
            model, effort = self.chat_model
            self.store.update_chat_models([model])
            self.store.select_chat_model(model, effort, str(OWNER))
        self.fri = fri = Fri()
        fri._connection.user = SimpleNamespace(id=FRI, display_name='Fri', bot=True, name='fri')
        fri.session = ControllerSession(self.client, self.steps, self)
        owned = callable(self.live) and not isinstance(self.live, httpx.AsyncBaseTransport)
        self.transport.live = self.live() if owned else self.live
        fri.chat = Chat(self.subscription, self.transport)
        self.world = World(fri, clock, self.steps, self, NAMES if self.scenario.names is None else self.scenario.names,
                           CHANNELS if self.scenario.channels is None else self.scenario.channels,
                           self.scenario.dms)
        self.world.edits_stick = self.scenario.edits_stick
        try:
            from fri.discord_out import install_transport
            install_transport(fri)
            contract = await fri.api('GET', '/fri/contract')
            if not compatible(contract):
                raise RuntimeError('synthetic controller contract is incompatible')
            fri.capabilities = frozenset(contract['capabilities'])  # As setup_hook does.
            self.agent = fri.agent = Agent(fri)
            self.agent.state = await fri.api('GET', '/agent/state')
            for index, action in enumerate(self.scenario.steps, 1):
                if isinstance(action, Wait):
                    clock.advance(action.seconds)
                elif isinstance(action, FailNextDelivery):
                    self.world.fail_next_delivery = True
                elif isinstance(action, Deny):
                    self.world.denied.add((action.channel, action.actor))
                elif isinstance(action, Inspect):
                    result = action.fn(self)
                    # A coroutine is run to its result; a Task or Future is a value (a test may start background work and return it).
                    self.inspections[action.label] = await result if inspect.iscoroutine(result) else result
                elif isinstance(action, (Pin, Edit, Delete, React, SetPermission, FailNextWrite)):
                    self.world.act(action)
                elif isinstance(action, HangNextDelivery):
                    self.world.hang_next_delivery = True
                elif isinstance(action, Pump):
                    await self.pump(action.steps)
                elif isinstance(action, Settle):
                    clock.advance(action.seconds)
                    await self.pump(action.steps)
                else:
                    label = action.label or f'step-{index}'
                    text = action.text
                    if action.canary:
                        self.canaries[label] = canary = canary_token(self.scenario.name, label)
                        text = f'{text} {canary}'
                    self.steps.append(Step(index, label, action.actor, action.channel,
                                           t=round(clock.now-self.start, 3), text=text, reply_to=action.reply_to))
                    if action.channel not in self.world.channels:  # Deleted: nobody can post there any more.
                        clock.advance(1)
                        continue
                    event = self.world.message(action.actor, text, action.channel,
                                               reference=action.reply_to, label=action.label)
                    self.born[label] = (len(self.sched.sequence), len(self.sched.kinds))  # First point it can be withdrawn.
                    if not action.wait:
                        self.turns.append(asyncio.ensure_future(fri.on_message(event)))
                        clock.advance(1)
                        continue
                    await fri.on_message(event)
                    await asyncio.gather(*fri.usage_deliveries)  # Sent off the reply's path: count it with its step.
                    clock.advance(1)
        finally:
            for turn in self.turns:  # A turn left hanging by a hung transport.
                turn.cancel()
            ended = await asyncio.gather(*self.turns, return_exceptions=True)
            await fri.close()
            # Work still running (a re-answer, a queued withdrawal) can reach a sink while it finishes: keep recording
            # until no task is left. What outlives SETTLE is cancelled, and its cancellation handling is recorded too.
            await self.settle()
            self.sched.stop()  # Harness cleanup from here on (the live transport, evaluate's reads) is not recorded.
            if owned:
                await self.transport.live.aclose()
            for outcome in ended:  # A dispatched turn that failed (a cancelled one is just teardown).
                if isinstance(outcome, Exception):
                    raise outcome

    def evaluate(self):
        results = []
        for check in self.scenario.checks:
            if check.scripted_only and self.mode == 'live':
                continue
            try:
                passed, detail = bool(check.test(self)), ''
            except Exception as exc:  # A failing check reports, never aborts the report.
                passed, detail = False, f'{type(exc).__name__}: {exc}'
            results.append({'name': check.name, 'passed': passed, 'known_gap': check.known_gap,
                            'detail': detail})
        return results

    def report(self):
        steps = [step.report() for step in self.steps]
        every = [*self.steps, self.cancellation]  # Totals count cancellation's work too; only `steps` leaves it out.
        calls = [(s.label, c) for s in every for c in s.controller]
        return {'scenario': self.scenario.name, 'mode': self.mode, 'synthetic': True,
                'model_calls': self.transport.calls, 'unused_script': self.transport.unused(),
                'controller_errors': [c.path for _, c in calls if c.status >= 500],
                'controller_rejections': [[label, c.path, c.status] for label, c in calls if 400 <= c.status < 500],
                'unexpected_rejections': [[label, c.path, c.status] for label, c in calls if 400 <= c.status < 500
                                          and c.path not in self.scenario.expected_rejections],
                'rejected_saves': [label for label, c in calls if c.rejected],
                'inference_failures': [[label, c.inference] for label, c in calls
                                       if c.inference and c.inference != 'completed'],
                'prompt_versions': sorted({m['prompt_version'] for s in every for m in s.model}),
                'tokens': {key: sum(s.tokens()[key] for s in every) for key in ('input_tokens', 'output_tokens')},
                'steps': steps, 'checks': self.results}


def failures(reports):
    """The single validity rule shared by pytest and the CLI; any entry makes a run unsuccessful."""
    skipped = [f"{report['scenario']} skipped: {report['skipped']}" for report in reports if 'skipped' in report]
    return skipped + [item for report in reports if 'checks' in report for item in
            [c['name'] for c in report['checks'] if c['detail'] or (not c['passed'] and not c['known_gap'])] +
            [f'controller error for {path}' for path in report['controller_errors']] +
            [f'controller {status} for {path} in {label}' for label, path, status in report['unexpected_rejections']] +
            [f'rejected save in {label}' for label in report['rejected_saves']] +
            [f'inference {status} in {label}' for label, status in report['inference_failures']] +
            [f'unused scripted {kind} responses: {count}' for kind, count in report['unused_script'].items()]]


def run(scenario, root=None, *, after=None, **kwargs):
    """Run one scenario and return its JSON-serializable report (checks evaluated in place).

    after(replay) is called once the run ends, while its temporary directory still exists.
    """
    def finish(directory):
        replay = Replay(scenario, directory, **kwargs).run()
        if after:
            after(replay)
        return replay.report()
    if root is not None:
        return finish(root)
    with tempfile.TemporaryDirectory(prefix='fri-replay-') as directory:
        return finish(directory)
