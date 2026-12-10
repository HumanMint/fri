"""Exercise durable work and publishing across controller/runtime boundaries offline."""

import asyncio
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi.testclient import TestClient

from fri.fri_chat import ChatResult
from fri.fri_context import ChatSource
from fri.fri_errors import ControllerRejected
from fri.fri_runner import run
from fri.state.api import create_app
from fri.state.config import Settings
from fri.state.fri_workspace_store import Workspace

SCOPE = {'guild_id': '123', 'user_id': '10', 'channel_id': '456', 'conversation_id': 'private:999'}


def source(offset=0, kind='discord_message', user='10', channel='999', guild=None):
    snowflake = str((int(time.time()*1000)-1420070400000) << 22 | offset)
    return ChatSource(id=snowflake, kind=kind, user_id=user, display_name='HumanMint', channel_id=channel, guild_id=guild)


def saved(work, *, text='exact text\nwith spacing  ', scope=SCOPE, event=None):
    return work.save(scope, event or source(), 0, '', 0, 'Intro', text, 'open')


def prepared(work):
    draft = saved(work)
    return work.prepare(SCOPE, source(1), 0, draft['id'], 1, '777')


def authorize(work, post):
    work.bind(post['id'], '888')
    return work.decide(post['id'], source(2, kind='discord_interaction'), '888', True)


@pytest.fixture
def api(tmp_path):
    settings = Settings(tmp_path/'api.db', '123', '10', 'runtime', 'worker', 'deploy',
                        workshop_channel_id='456', fri_token='fri')
    client = TestClient(create_app(settings))
    async def call(method, path, body=None):
        result = client.request(method, path, json=body, headers={'Authorization': 'Bearer fri'})
        if result.status_code >= 400:
            raise ControllerRejected(str(result.json()))
        return result.json()
    return client, call


def discord_harness(api, tmp_path):
    client, call = api
    work = Workspace(client.app.state.store)
    post = prepared(work)
    authorize(work, post)
    preview = SimpleNamespace(author=SimpleNamespace(id=50), edit=AsyncMock())
    original = SimpleNamespace(author=SimpleNamespace(id=10), edited_at=None)
    dm = SimpleNamespace(fetch_message=AsyncMock(side_effect=lambda mid: preview if mid == 888 else original))
    fri = SimpleNamespace(api=call, data=tmp_path, owner_id=10, guild_id=123, user=SimpleNamespace(id=50),
                          fetch_channel=AsyncMock(return_value=dm), http=SimpleNamespace(request=AsyncMock(return_value={'id': '987'})))
    return fri, work, post, original


def test_bounded_runner_can_recover_and_prepare_work_without_sending():
    async def scenario():
        kinds = ['work_list', 'work_read', 'channel_capabilities', 'prepare_post']
        fields = [{'work_id': ''}, {'work_id': ''}, {'channel_id': '1'}, {'work_id': '', 'version': 1, 'channel_id': '1'}]
        outputs = [ChatResult(action={'kind': kind, **field}, status='completed') for kind, field in zip(kinds, fields)]
        fri = SimpleNamespace(chat_once=AsyncMock(side_effect=outputs[1:]))
        actions = SimpleNamespace(private_evidence=False, execute=AsyncMock(side_effect=[{'items': []}, {'body': 'hello'}, {'channels': []}, {'post_preview': {'id': 'p'}}]))
        result, receipts, _ = await run(fri, actions, 'send my saved intro', {'actions': dict.fromkeys(kinds, {})}, outputs[0])
        assert result.post_preview == {'id': 'p'}
        assert len(receipts) == 4 and actions.execute.await_count == 4
        assert fri.chat_once.await_args.args[1]['action_results'] == receipts[:3]
    asyncio.run(scenario())

