"""Exercise Discord.py's real gateway parser and Fri handler with only wire I/O replaced."""

import asyncio
import json
import socket
from types import SimpleNamespace

import aiohttp
import discord
import pytest
from test_dev_eval import KEY, REPLY, REPLY_COST, REPLY_TOKENS, Wire, sse

from fri import fri_chat
from fri.evals import lab_reply
from fri.state import embed
from fri.state.embed import Controller
from integration.replay import lab_one_shot as shot
from integration.replay.lab import GUILD_FILE, GUILDS, TOKEN_FILES, LabRefused

GUILD, CHANNEL, DEV, PUPPET, OTHER = map(str, range(10**17, 10**17 + 5))
DEV_TOKEN, PUPPET_TOKEN = 'fictional-dev-bot', 'fictional-puppet-bot'
CANARY = 'unrelated fixture content'


def user(identity):
    return {'id': identity, 'username': 'marble' if identity == PUPPET else 'fri',
            'discriminator': '0', 'avatar': None, 'bot': True}


def member(identity):
    return {'user': user(identity), 'roles': [], 'joined_at': '2020-01-01T00:00:00Z', 'flags': 0}


class Socket:
    closed, close_code = False, None

    def __init__(self):
        self.frames = asyncio.Queue()
        self.sent = []
        self.frame(op=10, d={'heartbeat_interval': 60_000})

    async def send_str(self, body):
        self.sent.append(json.loads(body))

    def frame(self, **packet):
        self.frames.put_nowait(SimpleNamespace(type=aiohttp.WSMsgType.TEXT, data=json.dumps(packet)))

    def dispatch(self, kind, data):
        self.frame(op=0, t=kind, d=data, s=1)

    async def receive(self, **kwargs):
        return await self.frames.get()

    async def close(self, *, code):
        self.closed, self.close_code = True, code


class DiscordWire:
    def __init__(self):
        self.calls, self.clients, self.parsed, self.handled = [], [], [], []
        self.order, self.fail = 'before', None
        self.socket = Socket()
        self.channel = {'id': CHANNEL, 'guild_id': GUILD, 'type': 0, 'name': 'test-room',
                        'position': 0, 'permission_overwrites': []}
        self.roles = [{'id': GUILD, 'name': '@everyone', 'position': 0,
                       'permissions': str(discord.Permissions(view_channel=True, send_messages=True,
                                                              read_message_history=True).value)}]
        self.message_id = str(discord.utils.time_snowflake(discord.utils.utcnow()))
        self.prompt = {'id': self.message_id, 'channel_id': CHANNEL, 'guild_id': GUILD,
                       'type': 0, 'content': shot.PROMPT, 'author': user(PUPPET)}
        self.outside_reply_refused = False

    async def open(self, _http, url):
        assert self.calls[:2] == [(DEV_TOKEN, 'GET', GUILDS, None), (PUPPET_TOKEN, 'GET', GUILDS, None)]
        assert 'compress=' not in url
        self.socket.dispatch('READY', {'user': user(DEV), 'guilds': [{'id': GUILD, 'unavailable': True}],
                                      'session_id': 'fictional-session', 'resume_gateway_url': url})
        self.socket.dispatch('GUILD_CREATE', {'id': OTHER, 'name': CANARY})
        self.socket.dispatch('GUILD_CREATE', {'id': GUILD, 'unavailable': False, 'owner_id': OTHER,
                                             'channels': [self.channel, {**self.channel, 'id': OTHER, 'name': CANARY}],
                                             'members': [member(DEV), member(OTHER)], 'roles': self.roles,
                                             'presences': [CANARY]})
        return self.socket

    def messages(self):
        for differences in ({'channel_id': OTHER}, {'guild_id': OTHER}, {'author': user(OTHER)},
                            {'webhook_id': OTHER}, {'id': str(int(self.message_id) + 1)},
                            {'attachments': [{'filename': CANARY}]}, {}, {}):
            self.socket.dispatch('MESSAGE_CREATE', {**self.prompt, **differences})
        self.socket.dispatch('MESSAGE_UPDATE', {**self.prompt, 'content': CANARY})

    async def rest(self, token, method, path, body):
        self.calls.append((token, method, path, body))
        if method == 'GET':
            if path == GUILDS:
                return [{'id': GUILD}, *([{'id': OTHER}] if self.fail == 'membership' else [])]
            if path == '/users/@me':
                return user(DEV if token == DEV_TOKEN else PUPPET)
            if path == '/oauth2/applications/@me':
                return {**user(DEV), 'name': 'fri', 'description': '', 'owner': user(DEV), 'icon': None,
                        'verify_key': '', 'bot_public': False, 'bot_require_code_grant': False}
            if path == f'/channels/{CHANNEL}':
                if self.fail == 'channel' or self.fail == 'write-channel' and self.provider:
                    return {**self.channel, 'guild_id': OTHER}
                return self.channel
            if path == f'/guilds/{GUILD}/members/{PUPPET}':
                return member(PUPPET)
            if path == f'/guilds/{GUILD}/roles':
                return self.roles
            if path == f'/channels/{CHANNEL}/messages/{self.message_id}':
                return {**self.prompt, 'member': member(PUPPET)}
        if method == 'POST' and path == f'/channels/{CHANNEL}/messages':
            if token == PUPPET_TOKEN:
                assert body == {'content': shot.PROMPT}
                if self.fail == 'post-timeout':
                    await asyncio.Event().wait()
                if self.order == 'before':
                    self.messages()
                    await asyncio.sleep(0)
                    assert self.clients[0].early.keys() == {self.message_id, str(int(self.message_id) + 1)}
                    assert not self.parsed
                else:
                    asyncio.get_running_loop().call_soon(self.messages)
                if self.fail == 'post-receipt':
                    return {**self.prompt, 'author': user(OTHER)}
                return self.prompt
            assert token == DEV_TOKEN
            if self.fail == 'ambiguous-reply':
                raise OSError(CANARY)
            return {'id': str(int(self.message_id) + 2), 'type': 19, 'author': user(DEV), 'content': body['content'],
                    'channel_id': OTHER if self.fail == 'reply-receipt' else CHANNEL,
                    'message_reference': body['message_reference']}
        pytest.fail('unexpected Discord request')


@pytest.fixture
def lab(tmp_path, monkeypatch):
    wire = DiscordWire()
    monkeypatch.setattr(embed, 'Controller', Controller)  # Opt out of the repository-wide stub.
    env = {shot.LEDGER_ENV: str(tmp_path / 'ledger')}
    for index, (name, value) in enumerate(((shot.CHANNEL_FILE, CHANNEL), (GUILD_FILE, GUILD),
                                          (TOKEN_FILES['dev'], DEV_TOKEN), (TOKEN_FILES['puppet2'], PUPPET_TOKEN),
                                          (shot.KEY_FILE, KEY))):
        path = tmp_path / str(index)
        path.write_text(value)
        env[name] = str(path)
    # A configured puppet 1 is ignored completely.
    env[TOKEN_FILES['puppet1']] = str(tmp_path / 'missing')
    wire.provider = []
    def forbid():
        pytest.fail('the Lab used the ordinary provider credentials')

    async def provider(request):
        wire.provider.append(request)
        if wire.fail == 'model':
            return lab_reply.httpx2.Response(400, json={'error': {'message': CANARY}})
        return lab_reply.httpx2.Response(200, stream=Wire(sse(REPLY, REPLY_TOKENS)),
                                         headers={'content-type': 'text/event-stream'})

    monkeypatch.delenv('ANTHROPIC_CUSTOM_HEADERS', raising=False)
    monkeypatch.setattr(fri_chat, 'claude_key', forbid)
    monkeypatch.setattr(lab_reply.httpx2, 'AsyncHTTPTransport',
                        lambda **kwargs: lab_reply.httpx2.MockTransport(provider))

    async def open_socket(http, url):
        return await wire.open(http, url)

    monkeypatch.setattr(discord.http.HTTPClient, 'ws_connect', open_socket)
    start = shot.LabFri.setup_hook

    async def started(client):
        wire.clients.append(client)
        assert client.chat.lab_reply_budget.available()
        await start(client)
        client._connection.guild_ready_timeout = 0.05
        assert client.controller.settings.db.is_file()
        assert client.controller.settings.db.parent.parent == client.data.parent
        assert set(client.controller.settings.db.parent.parent.iterdir()) <= {client.data, client.controller.settings.db.parent}
        wire.ports = [port for _, _, port in client.controller.running]

    monkeypatch.setattr(shot.LabFri, 'setup_hook', started)
    parser = discord.state.ConnectionState.parse_message_create

    def parsed(state, data):
        wire.parsed.append(data)
        return parser(state, data)

    monkeypatch.setattr(discord.state.ConnectionState, 'parse_message_create', parsed)
    handler = shot.Fri.on_message

    async def handled(client, message):
        assert isinstance(message, discord.Message) and message.author.bot
        wire.handled.append(message)
        await handler(client, message)

    monkeypatch.setattr(shot.Fri, 'on_message', handled)
    chat_once = shot.LabFri.chat_once

    async def attempt_outside_reply(client, text, context):
        result = await chat_once(client, text, context)
        assert client.model_text == result.reply and not client.reply_attempted
        with pytest.raises(shot.LabRefused, match='gateway write refused'):
            await client.ws.send_as_json({'op': client.ws.PRESENCE, 'd': {}})
        outside = discord.PartialMessageable(state=client._connection, id=int(OTHER), guild_id=int(GUILD))
        legacy = discord.Message(channel=outside, data={**wire.prompt, 'channel_id': OTHER}, state=client._connection)
        with pytest.raises(discord.Forbidden):
            await legacy.reply(result.reply, mention_author=False, allowed_mentions=discord.AllowedMentions.none())
        wire.outside_reply_refused = True
        return result

    monkeypatch.setattr(shot.LabFri, 'chat_once', attempt_outside_reply)
    return wire, env


def check_closed(wire):
    client, = wire.clients
    assert client.is_closed() and wire.socket.closed
    assert client.session.closed and not client.controller.running
    assert not client.data.parent.exists()
    assert client.lag is client.watching is client.jpcall_config is client.sign_in_notice is None
    assert not client.health.is_running() and not client.owner_reviews.is_running()
    assert not client.agent.heartbeat.is_running() and not client.usage_deliveries
    for port in wire.ports:
        with pytest.raises(OSError), socket.create_connection(('127.0.0.1', port), timeout=1):
            pass


@pytest.mark.parametrize('order', ['before', 'after'])
def test_one_real_referenced_reply(lab, order, caplog):
    wire, env = lab
    wire.order = order
    with caplog.at_level('DEBUG'):
        receipt = asyncio.run(shot.run(env, call=wire.rest, seconds=15))
    assert CANARY not in caplog.text and GUILD not in caplog.text
    assert len(wire.parsed) == len(wire.handled) == len(wire.provider) == 1
    assert wire.parsed[0]['id'] == wire.message_id and wire.outside_reply_refused
    puppet, dev = [row for row in wire.calls if row[1] == 'POST']
    assert puppet == (PUPPET_TOKEN, 'POST', f'/channels/{CHANNEL}/messages', {'content': shot.PROMPT})
    token, method, path, body = dev
    assert (token, method, path) == (DEV_TOKEN, 'POST', f'/channels/{CHANNEL}/messages')
    assert str(body['message_reference']['message_id']) == wire.message_id
    assert str(body['message_reference']['channel_id']) == CHANNEL
    assert body['content'] == REPLY['reply']
    assert wire.calls[wire.calls.index(dev) - 1] == (DEV_TOKEN, 'GET', f'/channels/{CHANNEL}', None)
    with open(env[shot.LEDGER_ENV]) as handle:
        reserve, settle = map(json.loads, handle)
    assert reserve['run_id'] == settle['run_id'] == receipt.run_id
    assert settle['kind'] == 'settle' and settle['total_micros'] == receipt.cost_micros == REPLY_COST
    assert [item['op'] for item in wire.socket.sent] == [1, 2]
    assert wire.socket.sent[1]['d']['compress'] is False
    check_closed(wire)


@pytest.mark.parametrize('failure', ['membership', 'channel'])
def test_refused_preflight_never_starts_fri(lab, failure):
    wire, env = lab
    wire.fail = failure
    with pytest.raises(LabRefused):
        asyncio.run(shot.run(env, call=wire.rest))
    assert not wire.clients and not wire.provider
    assert all(method == 'GET' for _, method, _, _ in wire.calls)


@pytest.mark.parametrize(('failure', 'posts', 'models', 'reason'), [
    ('post-timeout', 1, 0, 'timed out'),
    ('post-receipt', 1, 0, 'post receipt'),
    ('model', 1, 1, 'did not deliver'),
    ('write-channel', 1, 1, 'could not handle'),
    ('ambiguous-reply', 2, 1, 'could not handle'),
    ('reply-receipt', 2, 1, 'could not handle'),
])
def test_failure_closes_both_listeners_without_retry(lab, failure, posts, models, reason):
    wire, env = lab
    wire.fail = failure
    with pytest.raises(LabRefused, match=reason):
        asyncio.run(shot.run(env, call=wire.rest, seconds=4 if failure == 'post-timeout' else 15))
    assert sum(method == 'POST' for _, method, _, _ in wire.calls) == posts
    assert len(wire.provider) == models
    check_closed(wire)


def test_visible_reply_without_durable_settlement_is_a_refusal(lab, monkeypatch):
    wire, env = lab
    write = lab_reply.Dev.write

    def refuse_settlement(dev, row):
        if row['kind'] == 'settle':
            raise OSError('synthetic settling write failure')
        return write(dev, row)

    monkeypatch.setattr(lab_reply.Dev, 'write', refuse_settlement)
    with pytest.raises(LabRefused, match='did not settle durably'):
        asyncio.run(shot.run(env, call=wire.rest, seconds=15))
    assert wire.clients[0].replied and len(wire.provider) == 1
    with open(env[shot.LEDGER_ENV]) as handle:
        assert [json.loads(line)['kind'] for line in handle] == ['reserve']
    check_closed(wire)
