"""A "look again" searches the speaker's own earlier question, as the controller still holds it, and nothing else."""

import asyncio
import datetime as dt
import itertools
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import discord
import pytest

from compat_tests.fri_actions_helpers import harness
from compat_tests.shared_helpers import RECEIPT, event, headers
from fri.fri_actions import OWN_TURNS, Actions

ASKED = 'can you explain the lantern heist quest in skyforge 3 and what not to do'
TOPIC = 'the lantern heist quest in skyforge 3'
AGAIN = 'could you look again about that same quest'
SCOPE = {'guild_id': '123', 'channel_id': '1', 'user_id': '20', 'conversation_id': 'public:1'}
IDS = itertools.count(1)


def source(user='20', age=0):
    at = dt.datetime.now(dt.timezone.utc)-dt.timedelta(seconds=age)
    return {'kind': 'discord_message', 'id': str(discord.utils.time_snowflake(at)+next(IDS)), 'user_id': user,
            'display_name': 'member', 'channel_id': '1', 'guild_id': '123'}


def said(store, text=ASKED, user='20', reply='nothing verified yet'):
    asked = source(user, age=120)
    store.save_chat('123', 'public:1', user, 0, text, reply, 'model', 'high', source=asked, provenance=[])
    return asked


def turn_b(monkeypatch, tmp_path, client, *, capable=True, invitation=None):
    """Turn B's actions, with the context the real controller gives and every call going to it."""
    fri, agent, _, _ = harness(monkeypatch, tmp_path)
    agent.state['web_search_enabled'] = True
    fri.capabilities = frozenset({OWN_TURNS} if capable else ())
    calls = []

    async def api(method, path, body=None):
        calls.append(path)
        response = client.request(method, path, headers=headers('fri'), json=body)
        if response.status_code >= 400:
            from fri.fri_errors import ControllerRejected
            raise ControllerRejected(response.json().get('detail'), response.status_code)
        return response.json()
    fri.api = api
    actions = Actions(agent, 20, 1, True)
    actions.scope, actions.message, actions.model, actions.effort = SCOPE, AGAIN, 'model', 'high'
    actions.event = event(user=20, channel=1, content=AGAIN)
    actions.event.id = int(source()['id'])
    # The earlier message, as Discord has it now: still there as they wrote it.
    actions.event.channel.fetch_message = AsyncMock(
        return_value=SimpleNamespace(author=SimpleNamespace(id=20), webhook_id=None, content=ASKED))
    actions.invitation = invitation
    actions.turn_context = client.post('/chat/context', headers=headers('fri'), json=SCOPE).json()
    actions.revision = actions.turn_context['revision']
    return fri, actions, calls


def found():
    return AsyncMock(return_value=({**RECEIPT, 'kind': 'web_search', 'query': TOPIC}, 'completed'))


def test_look_again_searches_the_speakers_own_earlier_question(monkeypatch, tmp_path, controls_api):  # noqa: F811
    async def scenario():
        client, controls = controls_api
        said(controls.store)
        fri, actions, calls = turn_b(monkeypatch, tmp_path, client)
        assert "own earlier message here when they ask to look again" in \
            (await actions.available())['web_search']['description']
        with patch.object(Actions, 'lookup_public', new=found()) as lookup:
            result = await actions.execute({'kind': 'web_search', 'query': TOPIC})
        lookup.assert_awaited_once_with(TOPIC)
        assert result['query'] == TOPIC and '/chat/research/start' in calls
        # The controller keeps the receipt it permitted, so "where did you find that" works next turn.
        controls.store.save_chat('123', 'public:1', '20', 0, AGAIN, 'checked', 'model', 'high',
                                 source={**source(), 'id': str(actions.event.id)},
                                 web_receipt={**RECEIPT, 'query': TOPIC}, provenance=[])
        assert controls.store.chat_context('123', 'public:1', '20')['web_research'][0]['query'] == TOPIC
        await fri.close()
    asyncio.run(scenario())


@pytest.mark.parametrize('case', ['another_member', 'fri_reply', 'edited_since', 'deleted_since', 'memory_off',
                                  'nowhere', 'private_detail'])
def test_look_again_never_searches_anything_else(monkeypatch, tmp_path, controls_api, case):  # noqa: F811
    async def scenario():
        client, controls = controls_api
        store = controls.store
        if case == 'another_member':
            said(store, user='30')
        elif case == 'fri_reply':
            said(store, text='what about that quest', reply='you mean '+TOPIC+'?')
        else:
            asked = said(store, ASKED+' friend@example.com' if case == 'private_detail' else ASKED)
        if case == 'memory_off':
            store.personal_control('20', 'disable')
            store.personal_control('20', 'enable')
        fri, actions, calls = turn_b(monkeypatch, tmp_path, client)
        if case.endswith('_since'):  # Taken back after Fri read its context: only the controller can tell.
            store.withdraw_turn('123', 'public:1', '20', asked['id'], deleted=case == 'deleted_since')
        query = {'nowhere': 'a topic nobody asked about', 'private_detail': 'friend@example.com'}.get(case, TOPIC)
        with patch.object(Actions, 'lookup_public', new=found()) as lookup:
            result = await actions.execute({'kind': 'web_search', 'query': query})
        lookup.assert_not_awaited()
        assert result['blocked'].endswith('Ask briefly which topic they mean.')
        assert 'own recent messages' in result['blocked']
        assert ('/chat/research/start' in calls) == case.endswith('_since')
        assert bool(actions.event.channel.fetch_message.await_count) == case.endswith('_since')
        await fri.close()
    asyncio.run(scenario())




@pytest.mark.parametrize('outside', [True, False])
def test_a_mention_invitation_stays_current_message_only(monkeypatch, tmp_path, controls_api, outside):  # noqa: F811
    async def scenario():
        client, controls = controls_api
        said(controls.store)
        invitation = SimpleNamespace(outside=outside, current=AsyncMock(return_value=True), require_current=AsyncMock())
        fri, actions, calls = turn_b(monkeypatch, tmp_path, client, invitation=invitation)
        assert 'look again' not in (await actions.available())['web_search']['description']
        assert 'own recent messages' not in actions.no_topic()['blocked']
        with patch.object(Actions, 'lookup_public', new=found()) as lookup, \
                patch.object(Actions, 'channels', new=AsyncMock(return_value={'1': None})):
            web = actions.invited_web if outside else actions.execute
            assert 'blocked' in await web({'kind': 'web_search', 'query': TOPIC})
        lookup.assert_not_awaited()
        assert '/chat/research/start' not in calls
        await fri.close()
    asyncio.run(scenario())




@pytest.mark.parametrize('case', ['edited', 'deleted', 'edited_unseen', 'deleted_unseen', 'webhook', 'held_back'])
def test_a_message_taken_back_while_fri_thinks_is_never_searched(monkeypatch, tmp_path, controls_api, case):  # noqa: F811
    """Taken back after Fri read its context, the controller not told yet: Fri itself sends nothing."""
    async def scenario():
        client, controls = controls_api
        asked = said(controls.store)
        fri, actions, calls = turn_b(monkeypatch, tmp_path, client)
        agent, gone = actions.agent, int(asked['id'])
        fetch = actions.event.channel.fetch_message
        if case == 'edited':  # As Agent.unchanged and the raw edit handler mark one.
            agent.withdraw(SimpleNamespace(id=gone, channel=SimpleNamespace(id=1)))
            fetch.return_value.content = 'never mind'
        elif case == 'deleted':  # As the raw delete handler does.
            agent.unsend(1, [gone], 123)
            fetch.side_effect = discord.NotFound(SimpleNamespace(status=404, reason='gone'), 'gone')
        elif case == 'edited_unseen':  # No event reached Fri: only Discord can tell.
            fetch.return_value.content = 'never mind'
        elif case == 'deleted_unseen':
            fetch.side_effect = discord.NotFound(SimpleNamespace(status=404, reason='gone'), 'gone')
        elif case == 'webhook':
            fetch.return_value.webhook_id = 5
        else:
            monkeypatch.setattr(agent.saved_turns, 'closed', lambda: True)
        with patch.object(Actions, 'lookup_public', new=found()) as lookup:
            result = await actions.execute({'kind': 'web_search', 'query': TOPIC})
        lookup.assert_not_awaited()
        assert result['blocked'].endswith('Ask briefly which topic they mean.')
        assert '/chat/research/start' not in calls
        await fri.close()
    asyncio.run(scenario())


@pytest.mark.parametrize('how', ['edited', 'deleted'])
def test_a_message_taken_back_after_the_permit_is_never_searched(monkeypatch, tmp_path, controls_api, how):  # noqa: F811
    """Taken back between the controller's permit and the request (an OAuth refresh, say): the fence stops it."""
    async def scenario():
        from fri.fri_errors import GateClosed
        client, controls = controls_api
        asked = said(controls.store)
        fri, actions, calls = turn_b(monkeypatch, tmp_path, client)
        agent, gone, permit = actions.agent, int(asked['id']), fri.api

        async def api(method, path, body=None):
            result = await permit(method, path, body)
            if path == '/chat/research/start':
                if how == 'edited':
                    agent.withdraw(SimpleNamespace(id=gone, channel=SimpleNamespace(id=1)))
                else:
                    agent.unsend(1, [gone], 123)
            return result
        fri.api, sent = api, []

        async def lookup(chat, query, model, effort, *, ready=None, **_):
            await ready()
            sent.append(query)
        monkeypatch.setattr('fri.fri_actions.routing_enabled', lambda _: False)
        monkeypatch.setattr('fri.fri_actions.lookup', lookup)
        with pytest.raises(GateClosed):
            await actions.execute({'kind': 'web_search', 'query': TOPIC})
        assert '/chat/research/start' in calls and not sent
        await fri.close()
    asyncio.run(scenario())
