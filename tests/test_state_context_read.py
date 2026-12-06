"""Trunk response goldens and admission checks for the shared context handler."""

import asyncio
import json
import threading
from dataclasses import replace

import pytest
import state_context_cases as cases
from fastapi.testclient import TestClient
from state_world import USER, body, make, raw
from test_state_context_evidence import PUBLIC, everyone, rebuild

from fri.kernel.audience import Audience
from fri.kernel.ids import ConversationId, UserId
from fri.state import api
from fri.state.errors import ContextRefused
from fri.state.facade import State
from fri.state.store import Conflict, Held

GOLDENS = json.loads(cases.GOLDEN.read_text())
BY_FLAGS = {cases.flag_key(flags): flags for flags in cases.FLAGS}
CASES = cases.cases()
KEYS = [(name, key) for name in CASES for key in GOLDENS[name]]


@pytest.fixture(autouse=True)
def frozen():
    with cases.Frozen():
        yield


@pytest.mark.parametrize('name,key', KEYS)
def test_the_route_answers_the_trunk_goldens(tmp_path, name, key):
    builder, conversation, _ = CASES[name]
    _, _, client, _ = cases.build(tmp_path, name, builder, conversation, None)
    assert cases.route(client, **cases.scope(conversation, **BY_FLAGS[key])) == GOLDENS[name][key]


@pytest.mark.parametrize('name,factory', [('mention', cases.mention_case), ('mention_expired', cases.expired_mention)])
def test_the_mention_route_answers_the_trunk_goldens(tmp_path, name, factory):
    _, _, client, _, request = factory(tmp_path)
    assert cases.route(client, **request) == GOLDENS[name]['----']


@pytest.mark.parametrize('name,key', [k for k in KEYS if k[1] in ('----', 'pssd')])
def test_the_facade_rebuilds_the_trunk_goldens(tmp_path, name, key):
    builder, conversation, _ = CASES[name]
    _, controller, _, _ = cases.build(tmp_path, name, builder, conversation, None)
    audience = (Audience.dm(UserId(USER), ConversationId(conversation)) if conversation == cases.DM else
                Audience.channel(ConversationId(conversation), everyone_can_read=True))
    ev = asyncio.run(State(controller).chat.context_evidence(
        body(conversation_id=conversation, **BY_FLAGS[key]), audience, everyone))
    assert cases.ANSWER_KEY.sub('turn:KEY', json.dumps(rebuild(ev))) == json.dumps(json.loads(GOLDENS[name][key]['text']))


@pytest.mark.parametrize('change,status', [
    ({'channel_id': '1'}, 403), ({'guild_id': '9999'}, 403),
    ({'guild_id': '9999', 'mention_grant': 'a' * 64}, 403), ({'mention_grant': 'a' * 64}, 403),
    ({'profiles': 2}, 422), ({'guild_id': 5}, 422),
])
def test_the_facade_returns_the_routes_refusal(tmp_path, change, status):
    builder, conversation, _ = CASES['public']
    _, controller, client, _ = cases.build(tmp_path, 'public', builder, conversation, None)
    change = {**change, **({'source': cases.src(5)} if 'mention_grant' in change else {})}
    request = body().model_copy(update=change)
    answer = client.post('/chat/context', headers={'Authorization': 'Bearer ' + cases.FRI},
                         json=request.model_dump(mode='json', warnings=False))
    assert answer.status_code == status
    with pytest.raises(ContextRefused) as caught:
        asyncio.run(State(controller).chat.context_evidence(request, Audience.server(), lambda _: None))
    assert (caught.value.status, caught.value.args[0]) == (status, answer.json()['detail'])


def test_the_facade_refuses_when_the_fri_credential_is_not_set(tmp_path):
    controller, _, _ = make(tmp_path)
    controller.settings = replace(controller.settings, fri_token='')
    controller.app = api.create_app(controller.settings)
    answer = raw(TestClient(controller.app))
    assert answer.status_code == 401
    with pytest.raises(ContextRefused) as caught:
        asyncio.run(State(controller).chat.context_evidence(body(), Audience.server(), lambda _: None))
    assert (caught.value.status, caught.value.args[0]) == (401, answer.json()['detail'])


@pytest.mark.parametrize('error,status', [(KeyError, 404), (Conflict, 409), (Held, 423)])
def test_the_facade_uses_the_routes_store_refusals(tmp_path, monkeypatch, error, status):
    controller, client, store = make(tmp_path)

    def refuse(*args):
        raise error('synthetic store refusal')

    monkeypatch.setattr(store, 'chat_context', refuse)
    answer = raw(client)
    assert answer.status_code == status
    with pytest.raises(ContextRefused) as caught:
        asyncio.run(State(controller).chat.context_evidence(body(), Audience.server(), lambda _: None))
    assert (caught.value.status, caught.value.args[0]) == (status, answer.json()['detail'])


def test_both_entry_points_call_the_same_handler(tmp_path, monkeypatch):
    controller, client, _ = make(tmp_path)
    calls = []
    real = api.read_chat_context

    def spy(settings, store, request):
        calls.append(threading.get_ident())
        return real(settings, store, request)

    monkeypatch.setattr(api, 'read_chat_context', spy)
    assert raw(client).status_code == 200
    asyncio.run(State(controller).chat.context_evidence(body(), PUBLIC, everyone))
    assert len(calls) == 2 and threading.get_ident() not in calls
