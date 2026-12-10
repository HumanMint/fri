"""Words or photos from before a memory erasure never reach the model after it."""

import asyncio
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from compat_tests.mention_helpers import attachment, environment
from compat_tests.panel_helpers import model, panel, shown, skipped
from fri.fri_chat import ChatResult

MARKER = 'the cedar marker'


def erase(store, user):
    store.personal_control(user, 'disable')
    store.personal_control(user, 'enable')
    time.sleep(0.01)


def test_a_panel_turn_submitted_before_the_member_erased_is_not_answered(monkeypatch, tmp_path):
    async def scenario():
        fri, agent, store, *_ = environment(monkeypatch, tmp_path, channel_id=1)
        asked, saved = [], []

        async def respond(text, context, ready):
            asked.append(text)
            await ready()
            return ChatResult(status='completed', reply='sure thing')

        model(fri, tmp_path, respond)
        api = fri.api

        async def recording(method, path, payload=None):
            if path == '/chat/turn':
                saved.append(payload)
            return await api(method, path, payload)

        fri.api = recording
        interaction = panel(fri)
        edit = interaction.edit_original_response.side_effect

        async def thinking(*args, **kwargs):
            if not getattr(thinking, 'done', False):
                thinking.done = True
                erase(store, '20')
            return SimpleNamespace(id=1234) if edit is None else await edit(*args, **kwargs)

        interaction.edit_original_response.side_effect = thinking
        try:
            await fri.chat_interaction(interaction, 'remember '+MARKER)
            assert asked == [] and saved == [] and shown(interaction) == skipped()
        finally:
            await fri.close()
    asyncio.run(scenario())


@pytest.mark.parametrize('when', ['before the erasure', 'after it'])
def test_a_post_from_before_its_authors_erasure_is_no_reply_target(monkeypatch, tmp_path, when):
    async def scenario():
        fri, agent, store, *_, message, calls, rows = environment(monkeypatch, tmp_path, channel_id=1)
        if when == 'after it':
            erase(store, '30')
        post = message('my answer is '+MARKER, user=30, age=0 if when == 'after it' else 60)
        if when == 'before the erasure':
            erase(store, '30')
        event = message('fri what do you make of that?', user=20)
        event.reference = SimpleNamespace(message_id=post.id, channel_id=1)
        event.reply.return_value = SimpleNamespace(id=event.id+1, content='hm')
        fri.chat_once.return_value = ChatResult(status='completed', reply='hm')
        try:
            with patch('fri.fri_agent.asyncio.sleep', new=AsyncMock()):
                await agent.handle(event)
            fri.chat_once.assert_awaited_once()
            assert (MARKER in str(fri.chat_once.await_args)) is (when == 'after it')
        finally:
            await fri.close()
    asyncio.run(scenario())


def test_the_speakers_photo_from_before_their_erasure_isnt_paired_with_their_next_message(monkeypatch, tmp_path):
    async def scenario():
        fri, agent, store, *_, message, calls, rows = environment(monkeypatch, tmp_path, channel_id=1)
        uri = 'data:image/png;base64,aGVsbG8='
        monkeypatch.setattr('fri.fri_images.load_image', AsyncMock(return_value=uri))
        photo = message('', user=20, age=20, attachments=[attachment(1)])
        erase(store, '20')
        event = message('fri what is this?', user=20)
        event.reference = SimpleNamespace(message_id=photo.id, channel_id=1)
        event.reply.return_value = SimpleNamespace(id=event.id+1, content='a cat')
        fri.chat_once.return_value = ChatResult(status='completed', reply='a cat')
        try:
            with patch('fri.fri_agent.asyncio.sleep', new=AsyncMock()):
                await agent.handle(event)
            fri.chat_once.assert_awaited_once()
            assert uri not in str(fri.chat_once.await_args)
        finally:
            await fri.close()
    asyncio.run(scenario())
