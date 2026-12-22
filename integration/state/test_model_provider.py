"""Choosing Fri's model provider (Claude-native groundwork): owner-only enum settings, Claude ids beside the plan's
catalog, usage receipts with provider and cost in a side table an older Gene ignores, and the monthly spend guard."""

import time
from pathlib import Path
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from fri.fri_provider import cost_micros, route
from fri.state.api import create_app
from fri.state.store import CLAUDE_MODELS, CLAUDE_SOFT_LIMIT, Conflict, Store
from state.conftest import request
from state.test_api import actor, headers
from state.test_fri_agent import setup_agent  # noqa: F401
from state.test_fri_mention_api import h, invited, post  # noqa: F401

ROOT = Path(__file__).resolve().parents[2]
BEFORE = '2827e85'  # Gene main before the provider settings: what a rollback goes back to.


def receipt(attempt, **extra):
    return {'attempt_id': attempt*32, 'model': 'claude-opus-5-5', 'effort': 'high', 'status': 'completed',
            'counters': {'input_tokens': 10, 'output_tokens': 2}, **extra}


def guard_rows(store):
    with store.connection() as db:
        return db.execute("SELECT count(*) FROM audit WHERE action='claude_spend_guard'").fetchone()[0]


def test_provider_settings_default_to_claude_on_new_installs(store):
    status = store.status()
    assert (status['provider'], status['model_provider'], status['claude_chat_model']) == ('claude', 'claude', '')
    assert status['claude_spend_guard'] is False


def test_provider_settings_are_owner_only_enums(setup_agent):  # noqa: F811
    store, settings, agent = setup_agent
    client = TestClient(create_app(settings))
    version = agent.state()['version']
    change = {'version': version, 'changes': {'model_provider': 'claude'}}
    assert client.post('/agent/settings', headers=headers('fri'), json={**actor('member'), **change}).status_code == 403
    assert store.status()['model_provider'] == 'claude'
    for changes in ({'model_provider': 'openai'}, {'model_provider': True}, {'model_provider': ['claude']},
                    {'claude_chat_model': 'claude-haiku-5-5'}, {'claude_chat_model': 'gpt-6.2-sol'},
                    {'claude_chat_model': None}, {'claude_chat_model': 'claude-opus-9-9'}):
        with pytest.raises(ValueError):
            agent.update(changes, version, 'owner')
    state = client.post('/agent/settings', headers=headers('fri'), json={
        **actor(), 'version': version, 'changes': {'model_provider': 'claude', 'claude_chat_model': 'claude-sonnet-5-5'}
    }).json()
    assert (state['provider'], state['model_provider'], state['claude_chat_model']) == (
        'claude', 'claude', 'claude-sonnet-5-5')
    # Beside config, not in it: Fri's owner-settings model reads config whole.
    assert 'model_provider' not in state['config'] and 'claude_chat_model' not in state['config']
    assert store.status()['provider'] == 'claude'
    agent.update({'claude_chat_model': ''}, version+1, 'owner')
    assert store.status()['claude_chat_model'] == ''


@pytest.mark.parametrize('model', ['claude-opus-5-6', 'claude-sonnet-5-6', 'claude-opus-5-5', 'claude-sonnet-5-5'])
def test_the_owner_can_store_each_claude_reply_model(setup_agent, model):  # noqa: F811
    store, settings, agent = setup_agent
    response = TestClient(create_app(settings)).post('/agent/settings', headers=headers('fri'), json={
        **actor(), 'version': agent.state()['version'], 'changes': {'claude_chat_model': model}})
    assert response.status_code == 200 and response.json()['claude_chat_model'] == model
    assert route(store.status(), 'gpt-6-luna', 'high')[0] == ('claude', model, 'high')


def test_a_model_this_version_does_not_know_survives_a_rollback(store):
    # What a later version stored: the owner's choice and its spend outlive a return to this one.
    with store.connection() as db:
        db.execute("UPDATE settings SET value='claude-opus-9-9' WHERE key='claude_chat_model'")
    reopened = Store(store.path)
    status = reopened.status()
    assert status['claude_chat_model'] == 'claude-opus-9-9'
    assert route(status, 'gpt-6.2-sol', 'high')[0] == ('claude', 'claude-opus-9-9', 'high')
    assert cost_micros('claude-opus-9-9', 10, 2) is None
    reopened.add_chat_usage('a'*32, 'claude-opus-9-9', 'high', 'completed', {}, provider='claude',
                            cost_micros=CLAUDE_SOFT_LIMIT)
    assert reopened.status()['claude_spend_guard'] is True


def test_claude_ids_stay_out_of_plan_settings_and_the_plan_catalog(setup_agent):  # noqa: F811
    # An older Fri or a rolled-back Gene sends chat_model and role models to the plan, so they stay plan ids.
    store, _, agent = setup_agent
    catalog = store.chat_models()
    assert catalog['claude_models'] == list(CLAUDE_MODELS) and catalog['provider'] == 'claude'
    before = store.status()['chat_model']
    with pytest.raises(Conflict):
        store.select_chat_model('claude-opus-5-5', 'high', 'owner')
    with pytest.raises(ValueError):
        agent.update({'attention_model': 'claude-haiku-5-5'}, agent.state()['version'], 'owner')
    store.update_chat_models(['gpt-6-luna', 'gpt-6.3-sol', 'claude-opus-5-5'])
    with store.connection() as db:
        assert not db.execute("SELECT 1 FROM chat_models WHERE id LIKE 'claude-%'").fetchone()
    assert store.status()['chat_model'] == before
    store.select_chat_model('gpt-6.3-sol', 'high', 'owner')
    assert store.status()['chat_model'] == 'gpt-6.3-sol'
    with pytest.raises(ValueError):  # A Claude-only refresh keeps the previous plan list.
        store.update_chat_models(['claude-opus-5-5'])
    assert 'gpt-6.3-sol' in store.chat_models()['models']
    with store.connection() as db:  # A catalog an older Gene saved can still list a Claude id.
        db.execute("INSERT INTO chat_models VALUES ('claude-opus-5-5')")
    with pytest.raises(Conflict):
        store.select_chat_model('claude-opus-5-5', 'high', 'owner')
    with pytest.raises(ValueError):
        agent.update({'attention_model': 'claude-opus-5-5'}, agent.state()['version'], 'owner')


def test_usage_receipts_with_and_without_provider_and_cost(client):
    old = receipt('a', model='gpt-6.2-sol')
    assert client.post('/chat/usage/report', headers=headers('fri'), json=old).status_code == 200
    for new in (receipt('b', provider='claude', cost_micros=1500), receipt('c', provider='claude', cost_micros=500),
                receipt('d', model='gpt-6.2-sol', provider='chatgpt', failover='rate_limited')):
        assert client.post('/chat/usage/report', headers=headers('fri'), json=new).status_code == 200
    for bad in ({'provider': 'openai'}, {'cost_micros': -1}, {'cost_micros': 'lots'}, {'cost_micros': 10**9+1},
                {'cost_micros': 2**63}, {'failover': 'x'*41}, {'failover': 'Rate Limited!'}, {'failover': 'other'}):
        assert client.post('/chat/usage/report', headers=headers('fri'), json=receipt('e', **bad)).status_code == 422
    rows = {(r['model'], r['provider']): r for r in client.post('/chat/usage', headers=headers('fri'),
                                                                 json=actor()).json()}
    assert rows[('claude-opus-5-5', 'claude')]['cost_micros'] == 2000
    assert rows[('claude-opus-5-5', 'claude')]['attempts'] == 2
    plan = rows[('gpt-6.2-sol', 'chatgpt')]
    assert plan['attempts'] == 2 and plan['cost_micros'] is None and plan['unknown_cost_attempts'] == 2
    by_role = client.post('/agent/usage', headers=headers('fri'), json=actor()).json()
    assert sorted((r['provider'], r['cost_micros']) for r in by_role) == [('chatgpt', None), ('claude', 2000)]
    with client.app.state.store.connection() as db:
        assert db.execute('SELECT failover FROM chat_usage_cost WHERE attempt_id=?', ('d'*32,)).fetchone()[0] == \
            'rate_limited'


def test_both_generations_of_a_claude_model_count_in_the_monthly_spend(client):
    def report(attempt, model, cost):
        assert client.post('/chat/usage/report', headers=headers('fri'), json=receipt(
            attempt, model=model, provider='claude', cost_micros=cost)).status_code == 200
        return client.get('/status', headers=headers('fri')).json()['claude_spend_guard']
    assert report('a', 'claude-opus-5-5', CLAUDE_SOFT_LIMIT-1500) is False
    assert report('b', 'claude-opus-5-6', 1500) is True  # Only together do they reach the limit.
    rows = {r['model']: r['cost_micros'] for r in client.post('/chat/usage', headers=headers('fri'), json=actor()).json()}
    assert rows == {'claude-opus-5-5': CLAUDE_SOFT_LIMIT-1500, 'claude-opus-5-6': 1500}


def test_worker_usage_takes_provider_and_cost(store):
    request(store)
    job = store.claim()
    store.add_usage(job['id'], job['lease'], 'attempt-1', 'gpt-6.2-sol', {'input_tokens': 1, 'output_tokens': 1})
    store.add_usage(job['id'], job['lease'], 'attempt-2', 'claude-opus-5-5', {'input_tokens': 1, 'output_tokens': 1},
                    'claude', 700)
    with pytest.raises(ValueError):
        store.add_usage(job['id'], job['lease'], 'attempt-3', 'x', {}, 'claude', True)
    rows = {r['provider']: r for r in store.usage()}
    assert rows['claude']['cost_micros'] == 700 and rows['chatgpt']['cost_micros'] is None


def test_the_spend_guard_falls_back_to_the_plan_at_the_limit_and_audits_once(store):
    store.update_chat_models(['gpt-6.2-sol'])
    with store.connection() as db:
        db.execute("UPDATE settings SET value='claude' WHERE key='model_provider'")
    last_month = time.time() - 40*86400
    with patch('fri.state.store.time.time', return_value=last_month):  # Last month's spend never counts.
        store.add_chat_usage('a'*32, 'claude-opus-5-5', 'high', 'completed', {}, provider='claude',
                             cost_micros=CLAUDE_SOFT_LIMIT)
    store.add_chat_usage('b'*32, 'claude-opus-5-5', 'high', 'completed', {}, provider='claude',
                         cost_micros=CLAUDE_SOFT_LIMIT-2)
    store.add_chat_usage('c'*32, 'gpt-6.2-sol', 'high', 'completed', {}, provider='chatgpt', cost_micros=10**9)
    assert store.status()['provider'] == 'claude' and guard_rows(store) == 0
    assert store.chat_context('guild', 'private:1', 'person')['provider'] == 'claude'
    store.add_chat_usage('d'*32, 'claude-opus-5-5', 'high', 'completed', {}, provider='claude', cost_micros=1)
    assert store.status()['provider'] == 'claude'
    store.add_chat_usage('e'*32, 'claude-opus-5-5', 'high', 'completed', {}, provider='claude', cost_micros=1)
    status = store.status()
    assert (status['provider'], status['model_provider'], status['claude_spend_guard']) == ('chatgpt', 'claude', True)
    context = store.chat_context('guild', 'private:1', 'person')
    assert context['provider'] == 'chatgpt' and context['claude_chat_model'] == ''
    assert store.chat_models()['provider'] == 'chatgpt'
    assert guard_rows(store) == 1


def test_the_spend_guard_also_blocks_claude_fallback_when_the_plan_is_primary(store):
    with store.connection() as db:
        db.execute("UPDATE settings SET value='chatgpt' WHERE key='model_provider'")
    store.add_chat_usage('a'*32, 'claude-opus-5-5', 'high', 'completed', {}, provider='claude',
                         cost_micros=CLAUDE_SOFT_LIMIT)
    context = store.chat_context('guild', 'private:1', 'person')
    assert context['model_provider'] == 'chatgpt'
    assert context['provider'] == 'chatgpt'
    assert context['claude_spend_guard'] is True
    assert guard_rows(store) == 1


def test_context_status_and_state_carry_the_effective_provider(h):  # noqa: F811
    _, scope, _ = invited(h)
    context = post(h, '/chat/context', scope).json()
    assert context['provider'] == 'claude' and context['claude_chat_model'] == ''
    plain = {**actor('20'), 'guild_id': '123', 'channel_id': '456', 'conversation_id': 'private:20'}
    assert post(h, '/chat/context', plain).json()['provider'] == 'claude'
    assert h.client.get('/status', headers=headers('fri')).json()['provider'] == 'claude'
    assert h.client.get('/agent/state', headers=headers('fri')).json()['provider'] == 'claude'


def test_an_existing_install_keeps_its_stored_provider(setup_agent):  # noqa: F811
    # Only new installs default to Claude: an upgrade never overrides the owner's stored choice.
    store, settings, agent = setup_agent
    version = agent.state()['version']
    for choice in ('chatgpt', 'claude'):
        with store.connection() as db:  # As a database written before this Gene: e18b986's marker absent.
            db.execute("DELETE FROM settings WHERE key='model_provider_flipped'")
            db.execute("UPDATE settings SET value=? WHERE key='model_provider'", (choice,))
        reopened = Store(store.path)
        assert reopened.status()['model_provider'] == choice
        from fri.state.fri_agent_store import AgentStore
        assert AgentStore(reopened, settings).state()['version'] == version


