"""Shared synthetic mention workflow helpers."""

import asyncio
import datetime as dt
import json
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import discord
import httpx
from fastapi.testclient import TestClient

from compat_tests.shared_helpers import headers
from compat_tests.test_fri_chat import response_event
from compat_tests.test_fri_runtime import configured
from fri.fri_agent import Agent
from fri.fri_chat import Chat, ChatResult
from fri.fri_errors import ControllerRejected
from fri.state.api import create_app
from fri.state.config import Settings
from fri.state.fri_agent_store import AgentStore


class TextChannel(SimpleNamespace):
    """A guild text channel to the kernel's audience check, which accepts only real channel types."""

    @property
    def __class__(self):  # isinstance(channel, discord.TextChannel), as a Mock(spec=...) is
        return discord.TextChannel

def environment(monkeypatch, tmp_path, *, channel_id=8, provider='chatgpt'):
    settings = Settings(tmp_path/'mentions.db', '123', '10', 'runtime-'+'x'*32,
        'worker-'+'x'*32, 'deploy-'+'x'*32, fri_token='fri-'+'x'*32,
        workshop_channel_id='456', agent_channels='1', web_search_enabled=True,
        test_guild_id='777', test_channel_id='7')
    client = TestClient(create_app(settings))
    store = client.app.state.store
    controller = AgentStore(store, settings)
    changes = {'enabled': True}
    if provider is not None and 'model_provider' in controller.state():
        changes['model_provider'] = provider
    controller.update(changes, 0, '10')
    fri = configured(monkeypatch)
    fri._connection.user = SimpleNamespace(id=99)
    agent = fri.agent = Agent(fri)
    agent.state = controller.state()
    agent.record = AsyncMock()
    calls, rows = [], {}
    permissions = discord.Permissions.all()
    guild = SimpleNamespace(id=123, me=fri.user)
    @asynccontextmanager
    async def typing():
        yield
    async def history(**kwargs):
        candidates = [m for m in rows.values() if m.id < kwargs['before'].id and
                      ('after' not in kwargs or discord.utils.snowflake_time(m.id) > kwargs['after'])]
        for item in sorted(candidates, key=lambda m: m.id, reverse=True)[:kwargs['limit']]:
            yield item
    channel = TextChannel(id=channel_id, guild=guild, parent_id=None, nsfw=False,
        name='channel', permissions_for=lambda _: permissions, history=history, typing=typing)
    channel.fetch_message = AsyncMock(side_effect=lambda mid: rows[mid])
    guild.fetch_channel = AsyncMock(return_value=channel)
    guild.fetch_member = AsyncMock(side_effect=lambda user: SimpleNamespace(id=user, bot=user == 99))
    guild.fetch_roles = AsyncMock(return_value=[])
    fri.get_channel = lambda cid: channel if cid == channel_id else None
    fri.get_guild = lambda gid: guild if gid == 123 else None
    async def api(method, path, payload=None):
        calls.append((path, payload))
        response = client.request(method, path, headers=headers('fri'), json=payload)
        if not response.is_success:
            raise ControllerRejected(response.text)
        return response.json()
    fri.api = api
    fri.chat_once = AsyncMock(return_value=ChatResult(status='completed', reply='that meme is doing a lot of work'))
    def message(text='<@99> what do you think?', *, user=20, age=0, attachments=()):
        mid = discord.utils.time_snowflake(dt.datetime.now(dt.timezone.utc)-dt.timedelta(seconds=age))
        while mid in rows:
            mid += 1
        item = Mock(spec=discord.Message, id=mid, content=text, channel=channel, guild=guild,
            author=SimpleNamespace(id=user, display_name=f'member {user}', bot=False), webhook_id=None,
            mentions=[fri.user] if '<@99>' in text or '<@!99>' in text else [],
            reference=None, attachments=list(attachments), embeds=[], edited_at=None, reply=AsyncMock())
        rows[mid] = item
        return item
    return fri, agent, store, controller, channel, message, calls, rows

def mention_lines(caplog):
    return [line for line in caplog.messages if line.startswith('Mention ')]


def model(fri, requests, *, attention=False, failures=0):
    def handler(request):
        requests.append(json.loads(request.content))
        if len(requests) <= failures:
            return httpx.Response(503)
        result = ({'action': 'quiet', 'source_id': '', 'reason': ''} if attention else
                  {'reply': 'okay', 'request_draft': None})
        return httpx.Response(200, text='data: ' + json.dumps(response_event(content=json.dumps(result))) + '\n\n')

    fri.api = getattr(fri, 'api', None) or AsyncMock(return_value={'ok': True})
    fri.chat = Chat(SimpleNamespace(access_token=lambda: 'synthetic-review'), httpx.MockTransport(handler))
    fri.chat.headers = AsyncMock(return_value={'Authorization': 'Bearer synthetic-review'})

def attachment(channel):
    return SimpleNamespace(url=f'https://cdn.discordapp.com/attachments/{channel}/1/meme.png',
        content_type='image/png', size=100, width=100, height=100, is_spoiler=lambda: False)

def gated_debounce():
    """Hold every burst's debounce until released, and wait for a message to join one."""
    released, real_sleep = asyncio.Event(), asyncio.sleep
    async def debounce(_):
        await released.wait()
    async def grouped(agent, event):
        while agent.bursts.group(event) is None:
            await real_sleep(0.01)
    return released, debounce, grouped

async def burst(agent, first, second):
    """`second` sent while `first` is still in its debounce, so one reply answers both."""
    released, debounce, grouped = gated_debounce()
    try:
        with patch('fri.fri_agent.asyncio.sleep', new=debounce):
            task = asyncio.create_task(agent.handle(first))
            await asyncio.wait_for(grouped(agent, first), 5)
            later = asyncio.create_task(agent.handle(second))
            await asyncio.wait_for(grouped(agent, second), 5)
            released.set()
            await asyncio.wait_for(asyncio.gather(task, later), 5)
    finally:
        released.set()
