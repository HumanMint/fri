"""Cancelling is the member's own explicit request: offered with the task tools, run through the real controller."""

import asyncio
from unittest.mock import AsyncMock

from compat_tests.reply_helpers import workflow
from compat_tests.test_fri_social import DM, api, confirmed  # noqa: F401
from fri.fri_chat import ChatResult
from fri.state.fri_social_store import Social


def test_a_direct_request_cancels_an_older_reminder_through_the_real_controller(api, monkeypatch, tmp_path):  # noqa: F811
    async def scenario():
        fri, _, event, client, _ = await workflow(monkeypatch, tmp_path, api, reply=False)
        social = Social(client.app.state.store)
        reminder = confirmed(social, 1)
        text = event.content = 'fri cancel my reminder to update the mods'
        fri.chat_once = AsyncMock(side_effect=[
            ChatResult(action={'kind': 'cancel_task', 'task_id': reminder['id']}, status='completed'),
            ChatResult(reply='cancelled it', status='completed')])
        try:
            result = await fri.talk(123, 999, 10, text, 'private', event=event)
            assert result.reply == 'cancelled it'
            assert {'list_tasks', 'cancel_task', 'schedule_task'} <= set(fri.chat_once.await_args_list[0].args[1]['actions'])
            row = social.reminder_list(DM)['items'][0]
            assert row['state'] == 'cancelled' and row['body'] == ''
        finally:
            await fri.close()
    asyncio.run(scenario())
