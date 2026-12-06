"""Trunk response goldens and admission checks for the shared context handler."""

import json
from dataclasses import replace

import pytest
import state_context_cases as cases
from fastapi.testclient import TestClient
from state_world import body, make, raw

from fri.state import api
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


def test_the_facade_refuses_when_the_fri_credential_is_not_set(tmp_path):
    controller, _, _ = make(tmp_path)
    controller.settings = replace(controller.settings, fri_token='')
    controller.app = api.create_app(controller.settings)
    answer = raw(TestClient(controller.app))
    assert answer.status_code == 401


@pytest.mark.parametrize('error,status', [(KeyError, 404), (Conflict, 409), (Held, 423)])
def test_the_facade_uses_the_routes_store_refusals(tmp_path, monkeypatch, error, status):
    controller, client, store = make(tmp_path)

    def refuse(*args):
        raise error('synthetic store refusal')

    monkeypatch.setattr(store, 'chat_context', refuse)
    answer = raw(client)
    assert answer.status_code == status
