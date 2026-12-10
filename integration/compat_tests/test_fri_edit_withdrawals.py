"""Edited posts are read fresh on later turns and rejected if edited before the model request."""
import asyncio
import copy
from types import SimpleNamespace
from unittest.mock import AsyncMock

import discord

from compat_tests.mention_helpers import environment
from compat_tests.test_fri_unsend import heard, model, no_debounce
from fri.fri_chat import ChatResult

MARKER = 'synthetic-private-marker'


async def edited(fri, rows, item, text='current safe words'):
    current = copy.copy(item)
    current.content, current.edited_at = text, discord.utils.utcnow()
    rows[item.id] = current
    await fri.on_raw_message_edit(SimpleNamespace(channel_id=1, message=current))
    return current


def test_a_post_edited_after_an_earlier_turn_carried_it_is_read_fresh_by_later_turns(monkeypatch, tmp_path):
    async def scenario():
        fri, agent, _, _, _, message, _, rows = environment(monkeypatch, tmp_path, channel_id=1)
        no_debounce(monkeypatch)
        regret = message('someone said ' + MARKER, user=21)
        requested = []

        def asking(text):
            item = message(text, user=20)
            item.reply.return_value = SimpleNamespace(id=item.id+1000, content='safe reply', edit=AsyncMock())
            return item

        async def respond(context, ready):
            await ready()
            requested.append(str({key: context.get(key) for key in ('recent', 'reply_target')}))
            return ChatResult(status='completed', reply='safe reply')

        model(fri, tmp_path, respond)
        try:
            await heard(agent, regret)
            await agent.handle(asking('fri hey'))
            assert MARKER in requested[-1] and regret.id in agent.looked
            await edited(fri, rows, regret)
            assert regret.id in agent.revised
            replying = asking('fri explain this')
            replying.reference = SimpleNamespace(message_id=regret.id, channel_id=1)
            for later in (asking('fri what now'), replying):
                await agent.handle(later)
                assert MARKER not in requested[-1] and 'current safe words' in requested[-1]
                assert later.reply.await_args.args[0] == 'safe reply'
        finally:
            await fri.close()
    asyncio.run(scenario())


def test_a_reply_target_edited_after_its_last_fetch_never_reaches_the_model(monkeypatch, tmp_path):
    async def scenario():
        fri, agent, store, _, _, message, _, rows = environment(monkeypatch, tmp_path, channel_id=1)
        no_debounce(monkeypatch)
        regret = message('someone said ' + MARKER, user=21)
        trigger = message('fri what does this mean')
        trigger.reference = SimpleNamespace(message_id=regret.id, channel_id=1)
        requested = []

        async def respond(context, ready):
            await ready()
            requested.append(str(context.get('reply_target')))
            return ChatResult(status='completed', reply='safe reply')

        model(fri, tmp_path, respond)
        can_read, editing = agent.can_read, []

        async def reading(*args):
            if regret.id in agent.looked and not editing:
                editing.append(await edited(fri, rows, regret))
            return await can_read(*args)

        agent.can_read = reading
        try:
            await agent.handle(trigger)
            assert editing and not requested
            assert MARKER not in str(trigger.reply.await_args_list)
            assert not store.chat_context('123', 'public:1', '20')['turns']
        finally:
            await fri.close()
    asyncio.run(scenario())
