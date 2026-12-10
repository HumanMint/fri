"""A message edited while waiting its turn is neither answered nor saved."""
import asyncio
import copy
import datetime as dt
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from compat_tests.mention_helpers import environment
from fri.fri_chat import ChatResult


def test_withdrawn_queued_message_is_neither_answered_nor_saved(monkeypatch, tmp_path):
    async def scenario():
        fri, agent, _, _, channel, message, calls, rows = environment(monkeypatch, tmp_path, channel_id=1)
        event = message('fri repeat my personal marker lavender-bicycle')
        fri.chat_once.return_value = ChatResult(status='completed', reply='lavender-bicycle')
        sent_notice = asyncio.Event()
        fri.busy.add(20)

        async def reply(text, **kwargs):
            sent_notice.set()
            return SimpleNamespace(id=event.id + 1, content=text, delete=AsyncMock())

        event.reply.side_effect = reply
        task = None
        try:
            with patch('fri.fri_agent.asyncio.sleep', new=AsyncMock()):
                task = asyncio.create_task(agent.handle(event))
                await asyncio.wait_for(sent_notice.wait(), 2)
                current = copy.copy(event)
                current.content = 'never mind'
                current.edited_at = dt.datetime.now(dt.timezone.utc)
                rows[event.id] = current
                fri.busy.discard(20)
                await asyncio.wait_for(task, 2)
            fri.chat_once.assert_not_awaited()
            assert not any(path == '/chat/turn' for path, _ in calls)
            assert not any(row['id'] == str(event.id) for group in agent.recent.values() for row in group)
        finally:
            fri.busy.discard(20)
            if task and not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
            await fri.close()
    asyncio.run(scenario())
