"""A "look again" searches the speaker's own earlier question, as the controller still holds it, and nothing else."""

import asyncio
import copy
import datetime as dt
import itertools
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import discord
import httpx
import pytest

from compat_tests.test_api import headers
from compat_tests.test_fri_actions import harness
from compat_tests.test_fri_research import RECEIPT
from compat_tests.test_fri_runtime import event
from compat_tests.test_gene_controls import controls_api  # noqa: F401
from fri.fri_actions import OWN_TURNS, Actions
from fri.fri_chat import Chat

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
                                  'older_controller', 'nowhere'])
def test_look_again_never_searches_anything_else(monkeypatch, tmp_path, controls_api, case):  # noqa: F811
    async def scenario():
        client, controls = controls_api
        store = controls.store
        if case == 'another_member':
            said(store, user='30')
        elif case == 'fri_reply':
            said(store, text='what about that quest', reply='you mean '+TOPIC+'?')
        else:
            asked = said(store)
        if case == 'memory_off':
            store.personal_control('20', 'disable')
            store.personal_control('20', 'enable')
        fri, actions, calls = turn_b(monkeypatch, tmp_path, client, capable=case != 'older_controller')
        if case.endswith('_since'):  # Taken back after Fri read its context: only the controller can tell.
            store.withdraw_turn('123', 'public:1', '20', asked['id'], deleted=case == 'deleted_since')
        query = 'a topic nobody asked about' if case == 'nowhere' else TOPIC
        with patch.object(Actions, 'lookup_public', new=found()) as lookup:
            result = await actions.execute({'kind': 'web_search', 'query': query})
        lookup.assert_not_awaited()
        assert result['blocked'].endswith('Ask briefly which topic they mean.')
        assert ('own recent messages' in result['blocked']) == (case != 'older_controller')
        assert ('/chat/research/start' in calls) == case.endswith('_since')
        await fri.close()
    asyncio.run(scenario())


def test_an_older_controller_keeps_todays_description(monkeypatch, tmp_path, controls_api):  # noqa: F811
    async def scenario():
        client, controls = controls_api
        said(controls.store)
        fri, actions, _ = turn_b(monkeypatch, tmp_path, client, capable=False)
        assert (await actions.available())['web_search']['description'] == (
            'Look up current public facts with live web access and sources. '
            'query is a short exact public question from the current message or pending web topic. '
            'Include what the user wants to know, not just a generic keyword. The isolated researcher can rewrite queries.')
        await fri.close()
    asyncio.run(scenario())


@pytest.mark.parametrize('outside', [True, False])
def test_a_mention_invitation_stays_current_message_only(monkeypatch, tmp_path, controls_api, outside):  # noqa: F811
    async def scenario():
        client, controls = controls_api
        said(controls.store)
        invitation = SimpleNamespace(outside=outside, current=AsyncMock(return_value=True), require_current=AsyncMock())
        fri, actions, calls = turn_b(monkeypatch, tmp_path, client, invitation=invitation)
        if outside:
            assert 'look again' not in (await actions.available())['web_search']['description']
        with patch.object(Actions, 'lookup_public', new=found()) as lookup, \
                patch.object(Actions, 'channels', new=AsyncMock(return_value={'1': None})):
            web = actions.invited_web if outside else actions.execute
            assert 'blocked' in await web({'kind': 'web_search', 'query': TOPIC})
        lookup.assert_not_awaited()
        assert '/chat/research/start' not in calls
        await fri.close()
    asyncio.run(scenario())


def test_the_plan_request_changes_only_in_the_web_search_description(monkeypatch, tmp_path, controls_api):  # noqa: F811
    async def scenario():
        client, controls = controls_api
        said(controls.store)
        offered = {}
        for capable in (False, True):
            fri, actions, _ = turn_b(monkeypatch, tmp_path, client, capable=capable)
            offered[capable] = await actions.available()
            await fri.close()
        if 'plan_prepare' in offered[True]:  # The clock, read twice.
            offered[True]['plan_prepare']['utc_now'] = offered[False]['plan_prepare']['utc_now']
        before, after = copy.deepcopy(offered[False]), copy.deepcopy(offered[True])
        assert before['web_search']['description'] != after['web_search']['description']
        before['web_search'].pop('description'), after['web_search'].pop('description')
        assert before == after
        requests = {}
        for capable, actions in offered.items():
            calls = []

            def handle(request, calls=calls):
                calls.append(json.loads(request.content))
                return httpx.Response(400, text='')
            chat = Chat(SimpleNamespace(access_token=lambda: 'fictional-token'), httpx.MockTransport(handle))
            await chat.respond(AGAIN, {'model': 'model', 'effort': 'high', 'facts': [], 'actions': actions,
                                       'source': {'kind': 'discord_message', 'id': '9', 'channel_id': '1'},
                                       'turns': [{'input': ASKED, 'reply': 'nothing verified yet'}],
                                       'speaker': {'user_id': '20', 'display_name': 'member'}, 'display_name': 'member'})
            requests[capable] = json.dumps(calls[0])
        old, new = (json.dumps(offered[c]['web_search']['description'])[1:-1] for c in (False, True))
        assert new in requests[True] and requests[True] == requests[False].replace(old, new)
    asyncio.run(scenario())
