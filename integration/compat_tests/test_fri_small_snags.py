"""Small snags, through the real admission path and the in-repo controller with a scripted reply model."""
import asyncio
from types import SimpleNamespace

import pytest

from compat_tests.mention_helpers import environment
from compat_tests.test_fri_times import delivered, model
from compat_tests.test_fri_unsend import no_debounce


async def configured_world(monkeypatch, tmp_path, replies):
    fri, agent, store, _, channel, message, calls, rows = environment(monkeypatch, tmp_path, channel_id=1)
    no_debounce(monkeypatch)
    fri.data = tmp_path
    fri.capabilities = frozenset((await fri.api('GET', '/fri/contract'))['capabilities'])
    sent = model(fri, tmp_path, replies)
    return fri, agent, store, channel, message, calls, rows, sent


async def settled(agent):
    await asyncio.gather(*agent.saved_turns.tasks)


def paths(calls):
    return [path for path, _ in calls]


# Item 5: in the dedicated channel, members talking to each other aren't Fri's turn.

async def dedicated_world(monkeypatch, tmp_path, replies=('mid take tbh',)):
    world = await configured_world(monkeypatch, tmp_path, list(replies))
    world[1].dedicated = 1
    return world


def to_member(message, event):
    theirs = message('this boss fight is rough', user=30, age=20)
    event.reference = SimpleNamespace(message_id=theirs.id, channel_id=1, resolved=theirs)


def mentioning_member(message, event):
    event.content = '<@30> look at this'
    event.mentions = [SimpleNamespace(id=30, bot=False)]


@pytest.mark.parametrize('aim', [to_member, mentioning_member])
def test_members_talking_to_each_other_in_the_dedicated_channel_only_join_the_live_view(monkeypatch, tmp_path, aim):
    async def scenario():
        fri, agent, _, _, message, _, _, sent = await dedicated_world(monkeypatch, tmp_path)
        try:
            event = message('honestly the second phase is worse')
            aim(message, event)
            texts = delivered(event)
            await agent.handle(event)
            await settled(agent)
            assert sent == [] and texts == []
            event.reply.assert_not_awaited()
            assert any(row['id'] == str(event.id) for row in agent.recent[1])
        finally:
            await fri.close()
    asyncio.run(scenario())


@pytest.mark.parametrize('to_fri', [False, True])
def test_plain_chat_and_replies_to_fri_in_the_dedicated_channel_are_still_answered(monkeypatch, tmp_path, to_fri):
    async def scenario():
        fri, agent, _, _, message, _, _, sent = await dedicated_world(monkeypatch, tmp_path)
        try:
            event = message('this game is so mid')
            if to_fri:
                said = message('skill issue', user=99, age=20)
                event.reference = SimpleNamespace(message_id=said.id, channel_id=1, resolved=said)
            texts = delivered(event)
            await agent.handle(event)
            await settled(agent)
            assert len(sent) == 1 and texts == ['mid take tbh']
        finally:
            await fri.close()
    asyncio.run(scenario())


def test_a_plain_forget_me_in_the_dedicated_channel_is_still_a_memory_control(monkeypatch, tmp_path):
    async def scenario():
        fri, agent, store, _, message, calls, _, sent = await dedicated_world(monkeypatch, tmp_path)
        try:
            event = message('forget me')
            texts = delivered(event)
            await agent.handle(event)
            await settled(agent)
            assert '/chat/memory/control' in paths(calls) and sent == []
            assert len(texts) == 1 and texts[0].startswith('done. i erased')
            assert store.chat_context('123', 'public:1', '20')['personal_memory']['enabled'] is False
        finally:
            await fri.close()
    asyncio.run(scenario())

