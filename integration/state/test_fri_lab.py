from dataclasses import replace

from fastapi.testclient import TestClient

from fri.state.api import create_app
from fri.state.fri_agent_store import AgentStore
from state.test_api import headers
from state.test_fri_agent import setup_agent as setup_agent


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
