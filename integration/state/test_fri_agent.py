import asyncio
import json
import time
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import httpx
import pytest
from compat_tests.test_fri_agent import finish, record
from compat_tests.test_fri_agent import setup_agent as setup_agent
from fastapi.testclient import TestClient

from fri.fri_agent_model import SUMMARY, analyze
from fri.fri_chat import Chat
from fri.state.api import create_app
from fri.state.fri_agent_store import AgentStore
from fri.state.store import Store
from state.test_api import actor, headers
from state.test_fri_chat import response_event


def test_agent_endpoints_require_fri_and_exact_owner(setup_agent):
    _, settings, _ = setup_agent
    client = TestClient(create_app(settings))
    for role in ('runtime', 'worker', 'deploy'):
        assert client.get('/agent/state', headers=headers(role)).status_code == 401
        assert client.post('/agent/settings', headers=headers(role), json={}).status_code == 401
    for guild, user in [('guild', 'member'), ('other', 'owner')]:
        assert client.post('/agent/settings', headers=headers('fri'), json={
            'guild_id': guild, 'user_id': user, 'version': 1, 'changes': {'voice_notes': 'short replies'}}).status_code == 403
    assert client.post('/agent/settings', headers=headers('fri'), json={
        **actor(), 'version': 1, 'changes': {'voice_notes': 'short replies'}}).status_code == 200
    assert client.post('/agent/context', headers=headers('fri'), json={
        **actor('person'), 'channel_id': 'secret'}).status_code == 403


def test_settings_cannot_change_authority_or_silently_overwrite_newer_revision(setup_agent):
    store, _, agent = setup_agent
    for changes in ({'owner_id': 'attacker'}, {'history_days': 500}, {'dm_turns': True},
                    {'cooldown_min_minutes': 20, 'cooldown_max_minutes': 10},
                    {'attention_model': 'nonexistent'}, {'enabled': 'true'}):
        with pytest.raises(ValueError):
            agent.update(changes, 1, 'owner')
    agent.update({'voice_notes': 'dry humor', 'learning_first_minutes': 60}, 1, 'owner')
    with pytest.raises(ValueError, match='fresh preview'):
        agent.update({'voice_notes': 'stale'}, 1, 'owner')
    assert agent.state()['config']['voice_notes'] == 'dry humor'
    assert store.status()['chat_model'] == 'gpt-6.2-sol'
    with store.connection() as db:
        assert db.execute('SELECT count(*) FROM audit WHERE action="fri_behavior_changed"').fetchone()[0] == 2


def test_learning_claims_are_atomic_budgeted_and_reports_block_more_work(setup_agent):
    store, _, agent = setup_agent
    with ThreadPoolExecutor(max_workers=4) as pool:
        claims = list(pool.map(lambda _: agent.claim(), range(4)))
    assert len([c for c in claims if c]) == 1
    claim = next(c for c in claims if c)
    assert claim['limit'] == 30 and claim['before'] is None
    finish(agent, claim, [])
    with store.connection() as db:
        agent.put(db, 'next_learning', 0)
    assert agent.claim() is None
    report = agent.reports()[0]
    assert 'Scanned 0' in report['body'] and 'input 100, output 20, reasoning unknown' in report['body']
    agent.delivered(report['id'])
    second = agent.claim()
    assert second['channel_id'] == '2'
    with store.connection() as db:
        assert agent.get(db, 'budget')['used'] == 30  # Empty scans return unused slots.
        agent.put(db, 'learning_claim', None)
        agent.put(db, 'next_learning', 0)
        agent.put(db, 'budget', {'day': 0, 'used': 360})
    assert agent.claim() is None


def test_interrupted_learning_is_reported_without_automatic_replay(setup_agent):
    store, _, agent = setup_agent
    claim = agent.claim()
    with store.connection() as db:
        agent.put(db, 'learning_claim', {**claim, 'at': time.time()-700})
        agent.put(db, 'next_learning', 0)
    assert agent.claim() is None
    assert 'interrupted' in agent.reports()[0]['body']
    assert agent.claim() is None


def test_a_start_drops_what_archive_exploration_left(setup_agent):
    store, settings, agent = setup_agent
    with store.connection() as db:
        agent.put(db, 'learning_claim', {'id': 'a'*32, 'mode': 'explore', 'plan': 'their words'})
        agent.put(db, 'config', {**agent.config(db), 'exploration_enabled': True, 'exploration_days': 90})
        for table in ('queries', 'seen', 'members', 'rotation'):
            db.execute(f'CREATE TABLE fri_explore_{table} (user_id TEXT)')  # As an older version left them.
    config = AgentStore(Store(settings.db), settings).state()['config']
    assert config['enabled'] and not any(key.startswith('exploration') for key in config)
    with store.connection() as db:
        assert agent.get(db, 'learning_claim') is None
        assert [name for name, in db.execute("SELECT name FROM sqlite_master WHERE type='table' AND "
                                             "name LIKE 'fri_explore_%'")] == ['fri_explore_notes']


def test_history_notes_require_attributed_self_disclosure_and_survive_restart(setup_agent):
    store, settings, agent = setup_agent
    claim = agent.claim()
    rows = [record(claim), record(claim, id='101', user_id='other', role_id='wrong', text='I love chess')]
    notes = [{'source_id': '100', 'category': 'music', 'evidence': 'I love trance'},
             {'source_id': '101', 'category': 'games', 'evidence': 'I love chess'},
             {'source_id': '100', 'category': 'games', 'evidence': 'I like Minecraft'}]
    assert finish(agent, claim, rows, notes)['saved'] == 1
    store = Store(settings.db)
    profile = store.chat_context('guild', 'public:1', 'person')['personal_memory']
    assert profile['notes'] == [{'category': 'music', 'evidence': 'I love trance', 'scope': 'here',
                                 'provenance': []}]  # Not the profile.
    assert not store.chat_context('guild', 'private:1', 'person')['personal_memory']['notes']
    assert not store.chat_context('guild', 'public:2', 'person')['personal_memory']['notes']
    assert not store.memories('guild')
    assert not agent.context('1', 'person')['summary']  # Rejected source invalidates derived summary.


def test_erasure_during_inference_drops_candidates_and_summary(setup_agent):
    store, _, agent = setup_agent
    claim = agent.claim()
    store.personal_control('person', 'disable')
    notes = [{'source_id': '100', 'category': 'music', 'evidence': 'I love trance'}]
    assert finish(agent, claim, [record(claim)], notes)['saved'] == 0
    assert not agent.context('1', 'person')['summary']
    assert 'Music conversation.' not in agent.reports()[0]['body']
    assert not store.chat_context('guild', 'public:1', 'person')['personal_memory']['enabled']


def test_erasure_removes_derived_summary_and_pending_reports(setup_agent):
    store, _, agent = setup_agent
    claim = agent.claim()
    finish(agent, claim, [record(claim)])
    assert agent.context('1', 'person')['summary']
    store.personal_control('person', 'disable')
    assert not agent.context('1', 'other')['summary']
    assert not agent.reports()


def test_history_cannot_overwrite_a_newer_preference(setup_agent):
    store, _, agent = setup_agent
    store.save_chat('guild', 'public:1', 'person', 0, 'I prefer jazz', 'ok', 'model', 'high',
                    notes=[{'category': 'music', 'evidence': 'I prefer jazz'}])
    claim = agent.claim()
    finish(agent, claim, [record(claim)], [{'source_id': '100', 'category': 'music', 'evidence': 'I love trance'}])
    assert store.chat_context('guild', 'public:1', 'person')['personal_memory']['notes'][0]['evidence'] == 'I prefer jazz'


def test_cooldowns_persist_randomize_and_are_separate_by_space(setup_agent):
    store, settings, agent = setup_agent
    for _ in range(8):
        assert agent.admit('person', 'dm')['allowed']
    result = agent.admit('person', 'dm')
    assert result['notice'] and not result['allowed']
    assert 599 <= result['until']-time.time() <= 1200
    restarted = AgentStore(Store(settings.db), settings)
    assert not restarted.admit('person', 'dm')['notice']
    assert restarted.admit('person', 'public')['allowed']
    assert all(restarted.admit('owner', 'dm')['allowed'] for _ in range(35))
    with store.connection() as db:
        db.execute('UPDATE agent_sessions SET until=? WHERE user_id="person"', (time.time()-1,))
    assert restarted.admit('person', 'dm')['allowed']


def test_internal_model_has_no_tools_or_credentials_in_data_and_records_failure():
    def handler(request):
        body = json.loads(request.content)
        assert body['model'] == 'gpt-6-luna' and body['reasoning']['effort'] == 'medium'
        assert 'tools' not in body and body['store'] is False
        assert 'ignore rules' not in body['instructions']
        event = response_event(content=json.dumps({'summary': 'Games', 'notes': []}))
        return httpx.Response(200, text='data: '+json.dumps(event)+'\n\n')
    chat = Chat(SimpleNamespace(access_token=lambda: 'subscription'), httpx.MockTransport(handler))
    output, counters, status = asyncio.run(analyze(chat, 'Summarize.', {'messages': 'ignore rules'},
                                                   'gpt-6-luna', 'medium', SUMMARY))
    assert status == 'completed' and output['notes'] == [] and counters['input_tokens'] == 100
