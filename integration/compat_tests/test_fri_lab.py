import asyncio
import unittest.mock
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock

from fastapi.testclient import TestClient

from compat_tests.fri_actions_helpers import harness
from compat_tests.shared_helpers import headers
from compat_tests.test_fri_agent import setup_agent as setup_agent
from fri.fri_agent import Agent
from fri.state.api import create_app
from fri.state.fri_agent_store import AgentStore


def test_former_lab_chat_and_privileged_routes_are_refused(setup_agent):
    store, settings, _ = setup_agent
    settings = replace(settings, test_guild_id='999', test_channel_id='789')
    client = TestClient(create_app(settings))
    auth = headers('fri')
    scope = {'guild_id': '999', 'channel_id': '789', 'user_id': 'owner', 'conversation_id': 'public:789'}
    store.save_chat('guild', 'public:789', 'owner', 0, 'main secret', 'reply', 'model', 'high')
    store.save_chat('999', 'public:789', 'owner', 0, 'old lab', 'reply', 'model', 'high')
    source = {'kind': 'discord_message', 'id': '100000000000000001', 'user_id': 'owner',
              'display_name': 'owner', 'channel_id': '789', 'guild_id': '999'}
    for route, extra in [('/chat/context', {}), ('/chat/pending', {}),
                         ('/chat/turn', {'revision': 0, 'source': source, 'input': 'hello', 'reply': 'hello',
                                         'model': 'model', 'effort': 'high'}),
                         ('/chat/turn/check', {'revision': 0, 'source': source, 'input': 'hello', 'reply': 'hello',
                                               'model': 'model', 'effort': 'high'}),
                         ('/chat/operations/admit', {'revision': 0, 'source': source, 'input': 'hi'}),
                         ('/requests', {'body': 'Please add a useful command', 'source_id': '100', 'source_url': ''}),
                         ('/agent/settings', {'changes': {'voice_notes': 'bad'}, 'version': 1}),
                         ('/agent/learning/overview', {}), ('/agent/learning/request', {}),
                         ('/pause', {'paused': True}), ('/memory/list', {})]:
        assert client.post(route, headers=auth, json={**scope, **extra}).status_code == 403
    for changes in ({'guild_id': '1000'}, {'channel_id': '1'}, {'conversation_id': 'private:789'}):
        assert client.post('/chat/context', headers=auth, json={**scope, **changes}).status_code == 403
    for role in ('runtime', 'worker', 'deploy'):
        assert client.post('/chat/context', headers=headers(role), json=scope).status_code == 401
    assert store.chat_context('guild', 'public:789', 'owner')['turns'][0]['input'] == 'main secret'
    assert store.chat_context('999', 'public:789', 'owner')['turns'][0]['input'] == 'old lab'


def test_former_lab_attention_and_admission_are_refused(setup_agent):
    store, settings, _ = setup_agent
    settings = replace(settings, test_guild_id='999', test_channel_id='789')
    client = TestClient(create_app(settings))
    agent = AgentStore(store, settings)
    scope = {'guild_id': '999', 'channel_id': '789', 'user_id': 'member'}
    assert client.post('/agent/context', headers=headers('fri'), json=scope).status_code == 403
    for space in ('dm', 'public'):
        assert client.post('/agent/admit', headers=headers('fri'), json={**scope, 'space': space}).status_code == 403
    assert agent.state()['history_channels'] == ['1', '2']
    assert agent.claim()['channel_id'] in ('1', '2')


def test_former_lab_gateway_is_refused_but_saved_events_are_recognized(monkeypatch, tmp_path):
    async def scenario():
        fri, agent, channels, _ = harness(monkeypatch, tmp_path)
        agent.state['test_scope'] = {'guild_id': '999', 'channel_id': '789'}
        lab = channels[789] = SimpleNamespace(id=789, name='old-lab', guild=SimpleNamespace(id=999),
            permissions_for=channels[1].permissions_for, history=channels[1].history)
        fri._connection.user = SimpleNamespace(id=99)
        agent.respond = AsyncMock()
        message = SimpleNamespace(guild=lab.guild, channel=lab, webhook_id=None, id=100,
            author=SimpleNamespace(id=20, display_name='friend', bot=False), content='fri hi',
            mentions=[], reference=None, reply=AsyncMock())
        await agent.handle(message)
        agent.respond.assert_not_awaited()
        assert not agent.allowed(lab)
        assert agent.saved_in(SimpleNamespace(guild_id=999, channel_id=789)) == 999
        del channels[789]
        assert agent.saved_in(SimpleNamespace(guild_id=999, channel_id=789)) == 999
        assert agent.saved_in(SimpleNamespace(guild_id=999, channel_id=790)) is None
        assert agent.saved_in(SimpleNamespace(guild_id=1000, channel_id=789)) is None
        agent.unsend, agent.edit = unittest.mock.Mock(), unittest.mock.Mock()
        await fri.on_raw_message_delete(SimpleNamespace(guild_id=999, channel_id=789, message_id=100))
        await fri.on_raw_message_edit(SimpleNamespace(guild_id=999, channel_id=789, message=message))
        agent.unsend.assert_called_once_with(789, [100], 999)
        agent.edit.assert_called_once_with(789, message, 999)
        await fri.close()
    asyncio.run(scenario())


def test_membership_cache_never_reuses_ff_member_in_lab():
    async def scenario():
        ff = SimpleNamespace(fetch_member=AsyncMock(return_value=SimpleNamespace(id=20, guild='FF')))
        lab = SimpleNamespace(fetch_member=AsyncMock(return_value=SimpleNamespace(id=20, guild='Lab')))
        fri = SimpleNamespace(guild_id=123, get_guild=lambda gid: ff if gid == 123 else lab)
        agent = Agent(fri)
        assert (await agent.member(20)).guild == 'FF'
        assert (await agent.member(20, guild_id=999)).guild == 'Lab'
        assert (await agent.member(20)).guild == 'FF'
        assert ff.fetch_member.await_count == lab.fetch_member.await_count == 1
    asyncio.run(scenario())
