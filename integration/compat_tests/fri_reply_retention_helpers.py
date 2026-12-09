import copy
from types import SimpleNamespace
from unittest.mock import AsyncMock

from compat_tests.fri_actions_helpers import harness
from compat_tests.red import runtime
from compat_tests.shared_helpers import headers

TARGET_TEXT = 'my recommendation was Paddington'


async def reply_workflow(monkeypatch, tmp_path, setup):
    client, controls = setup
    fri, agent, _, _ = harness(monkeypatch, tmp_path)
    fri._connection.user = SimpleNamespace(id=99)
    bot, runner, cog, _, member, channel, calls, message = await runtime()
    message.author = member
    original = copy.copy(message)
    original.id -= 1000 << 22
    original.author = SimpleNamespace(id=30, display_name='other friend', bot=False)
    original.content = TARGET_TEXT
    message.reference = SimpleNamespace(message_id=original.id, channel_id=channel.id)
    records = {message.id: message, original.id: original}
    channel.fetch_message = AsyncMock(side_effect=lambda mid: records[mid])
    requests = []
    async def api(method, path, data=None, role='fri'):
        if path == '/agent/admit':
            return {'allowed': True}
        requests.append((path, copy.deepcopy(data)))
        result = client.request(method, path, headers=headers(role), json=data)
        assert result.is_success, (path, result.text)
        return result.json()
    fri.api = api
    cog.api = lambda method, path, data=None: api(method, path, data, 'runtime')
    return fri, agent, bot, runner, cog, member, channel, calls, message, records, requests, controls
