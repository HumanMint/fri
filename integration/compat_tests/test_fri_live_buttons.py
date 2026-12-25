"""Fri's buttons work after a restart where they should, and say why when they refuse someone else."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import discord
import pytest

from compat_tests.fri_actions_helpers import harness
from fri.fri_memory_panel import MemoryLauncher
from fri.fri_requests import DraftView

FRI = 99


class Response:
    """An interaction's response, recording what was sent; done once anything was."""

    def __init__(self):
        self.calls = []

    def is_done(self):
        return bool(self.calls)

    async def send_message(self, *args, **kwargs):
        self.calls.append(('send', kwargs.get('content', args[0] if args else None), kwargs))

    async def edit_message(self, **kwargs):
        self.calls.append(('edit', kwargs.get('content'), kwargs))

    async def defer(self, **kwargs):
        self.calls.append(('defer', None, kwargs))


def click(fri, channel, *, user=20, custom_id='fri:memory:open:20', guild_id=123, message=None):
    followup = SimpleNamespace(send=AsyncMock(return_value=SimpleNamespace(delete=AsyncMock())))
    return Mock(spec=discord.Interaction, id=1300000000000000001, guild_id=guild_id, channel_id=channel.id,
                channel=channel, user=SimpleNamespace(id=user, display_name='friend'), client=fri,
                message=message or SimpleNamespace(id=500, author=fri.user, flags=SimpleNamespace(ephemeral=False)),
                data={'custom_id': custom_id, 'component_type': 2}, type=discord.InteractionType.component,
                response=Response(), followup=followup)


def said(interaction):
    """What the member was told: the ephemeral notices, in order."""
    sent = [text for kind, text, kwargs in interaction.response.calls if kind == 'send' and kwargs.get('ephemeral')]
    return sent + [call.kwargs['content'] for call in interaction.followup.send.await_args_list
                   if call.kwargs.get('ephemeral')]


def memory_open(fri, interaction):
    from fri.fri_memory_panel import MemoryOpen
    match = MemoryOpen.__discord_ui_compiled_template__.fullmatch(interaction.data['custom_id'])
    return MemoryOpen.from_custom_id(interaction, None, match)


def test_edit_my_memory_is_keyed_by_its_member_and_never_times_out():
    from fri.fri_memory_panel import MemoryOpen
    scope = {'guild_id': '123', 'user_id': '20', 'channel_id': '1', 'conversation_id': 'public:1'}
    launcher = MemoryLauncher(scope)
    [button] = launcher.children
    assert isinstance(button, MemoryOpen) and button.custom_id == 'fri:memory:open:20'
    # No timeout: discord.py drops a dynamic item's registration when a view holding one stops.
    assert launcher.timeout is None and button.member == 20


@pytest.mark.parametrize('where', ['channel', 'thread', 'dm'])
def test_edit_my_memory_opens_after_a_restart_with_the_scope_rebuilt_from_the_click(monkeypatch, tmp_path, where):
    async def scenario():
        fri, agent, channels, _ = harness(monkeypatch, tmp_path)
        fri._connection.user = SimpleNamespace(id=FRI)
        channel = channels[1]
        if where == 'thread':
            channel = SimpleNamespace(**{**vars(channel), 'id': 77, 'parent_id': 1})
            agent.allowed = lambda c: c.id in (1, 77)
        elif where == 'dm':
            channel = SimpleNamespace(id=6000)
        interaction = click(fri, channel, guild_id=None if where == 'dm' else 123)
        item = await memory_open(fri, interaction)  # A fresh item from the custom ID, as after a restart.
        expected = {'channel': {'guild_id': '123', 'user_id': '20', 'channel_id': '1', 'conversation_id': 'public:1'},
                    'thread': {'guild_id': '123', 'user_id': '20', 'channel_id': '1', 'conversation_id': 'public:77'},
                    'dm': {'guild_id': '123', 'user_id': '20', 'channel_id': '456', 'conversation_id': 'private:6000'}}
        try:
            with patch('fri.fri_memory_panel.show', new=AsyncMock()) as show, \
                    patch('fri.fri_memory_panel.allowed', new=AsyncMock(return_value=True)) as allowed:
                await item.callback(interaction)
            allowed.assert_awaited_once_with(fri, interaction, expected[where])  # Every panel check, rerun.
            show.assert_awaited_once_with(fri, interaction, expected[where])
            assert said(interaction) == []
        finally:
            await fri.close()
    asyncio.run(scenario())


def test_edit_my_memory_opens_only_the_clickers_own_and_says_why_otherwise(monkeypatch, tmp_path):
    async def scenario():
        fri, agent, channels, _ = harness(monkeypatch, tmp_path)
        fri._connection.user = SimpleNamespace(id=FRI)
        try:
            with patch('fri.fri_memory_panel.show', new=AsyncMock()) as show:
                stranger = click(fri, channels[1], user=30)
                await (await memory_open(fri, stranger)).callback(stranger)
                assert said(stranger) == ['not your button.']
                agent.member.return_value = None  # The member left: their own button can't open it either.
                left = click(fri, channels[1])
                await (await memory_open(fri, left)).callback(left)
                assert said(left) == ['can’t open that from here anymore.']
            show.assert_not_awaited()
            stranger.followup.send.assert_not_awaited()
        finally:
            await fri.close()
    asyncio.run(scenario())


def test_fri_registers_the_persistent_buttons():
    from fri.fri import persistent_buttons
    from fri.fri_memory_panel import MemoryOpen
    assert MemoryOpen in persistent_buttons()


def drafts():
    cog = SimpleNamespace(owner_id=10, guild_id=123, workshop_id=456, user=SimpleNamespace(id=FRI), api=AsyncMock(),
                          agent=SimpleNamespace(member=AsyncMock(return_value=object()), allowed=lambda c: c.id == 1))
    return cog, SimpleNamespace(id=1, parent_id=None)


def test_someone_elses_request_draft_says_so_instead_of_failing():
    async def scenario():
        cog, channel = drafts()
        view = DraftView(cog, 20, 'Add a queue command')
        stranger = click(cog, channel, user=30, custom_id='fri:request:preview:'+'a'*32)
        assert not await view.interaction_check(stranger)
        assert said(stranger) == ['not your button.']
        owner = click(cog, channel, custom_id='fri:request:preview:'+'a'*32)
        assert await view.interaction_check(owner) and said(owner) == []
    asyncio.run(scenario())


def test_someone_else_clicking_the_owners_settings_preview_hears_why(monkeypatch, tmp_path):
    from fri.fri_agent import BehaviorPreview
    async def scenario():
        fri, agent, channels, _ = harness(monkeypatch, tmp_path)
        fri._connection.user = SimpleNamespace(id=FRI)
        fri.owner_id = 10
        view = BehaviorPreview(agent, {'voice_notes': 'brief'}, 1)
        try:
            stranger = click(fri, channels[1], user=30, custom_id='fri:behavior:next')
            assert not await view.interaction_check(stranger)
            assert said(stranger) == ['not your button.']
            owner = click(fri, channels[1], user=10, custom_id='fri:behavior:next')
            assert await view.interaction_check(owner) and said(owner) == []
        finally:
            await fri.close()
    asyncio.run(scenario())


def test_a_timed_out_draft_or_preview_takes_its_buttons_off_the_reply(monkeypatch, tmp_path):
    from fri.fri_agent import BehaviorPreview
    async def scenario():
        cog, _ = drafts()
        cog.private_panels = SimpleNamespace(close=AsyncMock())
        draft = DraftView(cog, 20, 'Add a queue command')
        draft.message = SimpleNamespace(edit=AsyncMock())
        await draft.on_timeout()
        draft.message.edit.assert_awaited_once_with(view=None)
        fri, agent, _, _ = harness(monkeypatch, tmp_path)
        preview = BehaviorPreview(agent, {'voice_notes': 'brief'}, 1)
        preview.message = SimpleNamespace(edit=AsyncMock(side_effect=discord.NotFound(Mock(status=404), 'gone')))
        try:
            await preview.on_timeout()  # Deleted meanwhile: nothing to take off, and nothing raised.
            preview.message.edit.assert_awaited_once_with(view=None)
        finally:
            await fri.close()
    asyncio.run(scenario())


def test_a_draft_previewed_in_place_leaves_its_message_to_the_preview():
    async def scenario():
        cog, channel = drafts()
        draft = DraftView(cog, 20, 'Add a queue command')
        reply = draft.message = SimpleNamespace(edit=AsyncMock())
        dm = click(cog, channel, guild_id=None, custom_id='fri:request:preview:'+draft.source_id)
        await draft.preview(dm)
        preview = dm.response.calls[0][2]['view']
        cog.private_panels = SimpleNamespace(close=AsyncMock())
        await draft.on_timeout()  # The preview shows on that message now, and may still be running.
        reply.edit.assert_not_awaited()
        assert preview.preview_interaction is dm
    asyncio.run(scenario())


def test_a_reply_hands_its_view_the_message_it_went_out_on(monkeypatch, tmp_path):
    from compat_tests.mention_helpers import environment
    from fri.fri_chat import ChatResult
    async def scenario():
        fri, agent, _, _, _, message, _, _ = environment(monkeypatch, tmp_path, channel_id=1)
        event = message('fri draft a request for a queue command')
        sent = SimpleNamespace(id=event.id+1, content='here is the draft')
        event.reply.return_value = sent
        fri.chat_once.return_value = ChatResult(status='completed', reply='here is the draft',
                                                draft='Add a queue command to the music cog')
        try:
            with patch('fri.fri_agent.asyncio.sleep', new=AsyncMock()):
                await agent.handle(event)
            view = event.reply.await_args.kwargs['view']
            assert isinstance(view, DraftView) and view.message is sent
        finally:
            await fri.close()
    asyncio.run(scenario())
