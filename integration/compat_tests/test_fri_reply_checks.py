"""Reply checks through the real controller: identity-free pairs in, labels from fixed lists out."""

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import discord
import pytest

import fri.fri_reply_checks as module
from compat_tests.mention_helpers import TextChannel
from compat_tests.reply_helpers import controller as controller
from compat_tests.reply_helpers import save as save
from compat_tests.shared_helpers import headers
from fri.fri_agent import Agent
from fri.fri_errors import ControllerRejected
from fri.fri_protocol import contract
from fri.fri_reply_checks import SCHEMA, check
from fri.state.fri_agent_store import AgentStore

FINDING = {'category': 'misunderstood', 'severity': 'medium', 'topic': 'games',
           'fix': 'answer_the_actual_question'}


def runtime(client, calls, monkeypatch, model=None):
    async def api(method, path, payload=None):
        response = client.request(method, path, json=payload, headers=headers('fri'))
        calls.append(path)
        if response.status_code >= 400:
            raise ControllerRejected(response.json()['detail'])
        return response.json()

    async def sign_in():
        calls.append('sign-in')
        return {'Authorization': 'Bearer test'}
    agent = Agent(SimpleNamespace(owner_id=10, guild_id=123, workshop_id=456, api=api,
                                  chat=SimpleNamespace(headers=sign_in),
                                  capabilities=frozenset(contract()['capabilities'])))
    agent.record = AsyncMock()
    if model:
        monkeypatch.setattr(module, 'analyze', model)
    return agent


def test_a_flagged_follow_up_becomes_a_labelled_finding(controller, monkeypatch):
    store, client = controller
    save(store, 'whats the best class for the new raid', 'tank. obviously.', ago=90)
    save(store, 'i asked about the raid not pvp, read it again', 'fine. for the raid, healer.')
    seen, calls = [], []

    async def model(chat, instruction, data, name, effort, schema, headers):
        assert headers == {'Authorization': 'Bearer test'}  # Signed in before the claim, not after.
        seen.append((name, effort, schema, data))
        return {'findings': [{**FINDING, 'pair_id': data['pairs'][0]['id']}]}, {'input_tokens': 9}, 'completed'

    agent = runtime(client, calls, monkeypatch, model)
    assert asyncio.run(check(agent)) == {'kept': 1, 'pairs': 1}
    assert calls[:2] == ['sign-in', '/agent/reply-checks/claim']
    name, effort, schema, data = seen[0]
    assert (name, effort, schema) == ('gpt-6-luna', 'low', SCHEMA)
    agent.record.assert_awaited_once_with('attention', 'gpt-6-luna', 'low', {'input_tokens': 9}, 'completed',
                                          'reply_check', deliver=False)
    assert data['pairs'][0]['earlier']['member'] == 'whats the best class for the new raid'
    assert '"20"' not in json.dumps(data) and 'public:1' not in json.dumps(data)
    overview = client.post('/agent/reply-checks/overview', headers=headers('fri'),
                           json={'guild_id': '123', 'user_id': '10'}).json()
    assert overview['categories'] == {'misunderstood': 1}
    assert {key: overview['themes'][0][key] for key in ('category', 'topic', 'fix', 'count')} == {
        'category': 'misunderstood', 'topic': 'games', 'fix': 'answer_the_actual_question', 'count': 1}
    assert asyncio.run(check(agent)) is None  # Nothing new, no model call.
    assert len(seen) == 1


def test_a_failed_model_call_is_reported_and_retried(controller, monkeypatch):
    store, client = controller
    save(store, 'remind me at 9', 'done.', ago=60)
    save(store, 'you never set it', 'ugh. setting it now.')
    statuses = iter(['failed', 'completed'])

    async def model(*_, **__):
        return {}, {}, next(statuses)

    agent = runtime(client, [], monkeypatch, model)
    assert asyncio.run(check(agent)) == {'kept': 0, 'pairs': 1}
    with store.connection() as db:
        AgentStore.put(db, 'next_reply_check', 0)
    assert asyncio.run(check(agent)) == {'kept': 0, 'pairs': 1}
    with store.connection() as db:
        assert [row[0] for row in db.execute('SELECT status FROM fri_reply_check_runs ORDER BY at')] == [
            'failed', 'completed']




@pytest.mark.parametrize('guild', [None, SimpleNamespace(id=123)])
def test_owner_can_read_the_summary_only_in_dms(controller, guild, monkeypatch):
    store, client = controller
    agent = runtime(client, [], monkeypatch)
    place = TextChannel(id=2, guild=guild) if guild else Mock(spec=discord.DMChannel, guild=None, id=2, recipient=SimpleNamespace(id=10))
    message = SimpleNamespace(id=1, author=SimpleNamespace(id=10), guild=guild, channel=place, reply=AsyncMock())
    assert asyncio.run(agent.owner_control(message, 'show reply checks'))
    text = message.reply.await_args.args[0]
    assert text == 'dm me for that one.' if guild else text.startswith('no unhappy follow-ups in the last 7 days')
    member = SimpleNamespace(author=SimpleNamespace(id=20), guild=None, reply=AsyncMock())
    assert not asyncio.run(agent.owner_control(member, 'show reply checks'))


