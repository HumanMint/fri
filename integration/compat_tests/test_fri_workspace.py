"""Exercise durable work and publishing across controller/runtime boundaries offline."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

from fri.fri_chat import ChatResult
from fri.fri_runner import run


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

