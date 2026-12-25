import copy
import datetime as dt
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import discord
import pytest
from fastapi.testclient import TestClient

from compat_tests.fri_actions_helpers import harness
from compat_tests.red import runtime
from compat_tests.shared_helpers import headers
from compat_tests.test_fri_social import source
from fri.state.api import create_app
from fri.state.config import Settings
from fri.state.fri_agent_store import AgentStore
from fri.state.store import Store


async def workflow(monkeypatch, tmp_path, connection, *, private=True, reply=True):
    client, call = connection
    fri, agent, _, _ = harness(monkeypatch, tmp_path)
    fri.api = call
    fri._connection.user = SimpleNamespace(id=99, display_name='Fri', bot=True)
    guild = None if private else SimpleNamespace(id=123, me=fri.user)
    channel = Mock(spec=discord.DMChannel, id=999, history=Mock(return_value=AsyncMock())) if private else SimpleNamespace(
        id=456, guild=guild, permissions_for=lambda _: discord.Permissions.all(), history=Mock(return_value=AsyncMock()))
    current = Mock(spec=discord.Message, id=int(source(20, public=not private).id),
        content='fri remind me about that' if private else 'fri help us choose times for that game',
        author=SimpleNamespace(id=10, display_name='Owner', bot=False), guild=guild, channel=channel,
        webhook_id=None, edited_at=None, attachments=[], embeds=[], reference=None,
        reply=AsyncMock(return_value=SimpleNamespace(id=888)))
    target = Mock(spec=discord.Message, id=current.id-(1000 << 22), content='Paddington game tomorrow at seven',
        author=fri.user if private else SimpleNamespace(id=30, display_name='Other member', bot=False),
        guild=guild, channel=channel, webhook_id=None, edited_at=None, attachments=[], embeds=[])
    if reply:
        current.reference = SimpleNamespace(message_id=target.id, channel_id=channel.id)
    channel.fetch_message = AsyncMock(side_effect=lambda mid: target if mid == target.id else current)
    return fri, agent, current, client, target


@pytest.fixture
def controller(tmp_path):
    settings = Settings(tmp_path/'reply-checks.db', '123', '10', 'runtime-'+'x'*32, 'worker-'+'x'*32,
                        'deploy-'+'x'*32, workshop_channel_id='456', fri_token='fri-'+'x'*32, agent_channels='1')
    store = Store(settings.db)
    store.update_chat_models(['gpt-6-luna', 'gpt-6.1-sol'])
    agent = AgentStore(store, settings)
    agent.update({'enabled': True, 'reply_check_enabled': True}, 0, '10')
    with store.connection() as db:  # As if checks were switched on yesterday.
        agent.put(db, 'reply_check_since', time.time()-86400)
        agent.put(db, 'reply_check_cursor', None)
    return store, TestClient(create_app(settings))


def save(store, text, reply, user='20', ago=0):
    source = {'kind': 'discord_message', 'id': str(discord.utils.time_snowflake(dt.datetime.now(dt.timezone.utc))),
              'user_id': user, 'channel_id': '1', 'guild_id': '123', 'display_name': 'friend'}
    store.save_chat('123', 'public:1', user, 0, text, reply, 'gpt-6.1-sol', 'high', source=source,
                    provenance=[], verbatim=True)
    with store.connection() as db:
        db.execute('UPDATE chat_turns SET at=at-? WHERE id=(SELECT max(id) FROM chat_turns)', (ago,))


TARGET_TEXT = 'my recommendation was Paddington'


async def reply_workflow(monkeypatch, tmp_path, setup):
    client, controls = setup
    fri, agent, _, _ = harness(monkeypatch, tmp_path)
    fri._connection.user = SimpleNamespace(id=99)
    bot, runner, cog, _, member, channel, calls, message = await runtime()
    message.author = member
    original = copy.copy(message)
    original.id -= 1000 << 22
    original.author = SimpleNamespace(id=30, display_name='other friend', bot=False)
    original.content = TARGET_TEXT
    message.reference = SimpleNamespace(message_id=original.id, channel_id=channel.id)
    records = {message.id: message, original.id: original}
    channel.fetch_message = AsyncMock(side_effect=lambda mid: records[mid])
    requests = []
    async def api(method, path, data=None, role='fri'):
        if path == '/agent/admit':
            return {'allowed': True}
        requests.append((path, copy.deepcopy(data)))
        result = client.request(method, path, headers=headers(role), json=data)
        assert result.is_success, (path, result.text)
        return result.json()
    fri.api = api
    cog.api = lambda method, path, data=None: api(method, path, data, 'runtime')
    return fri, agent, bot, runner, cog, member, channel, calls, message, records, requests, controls
