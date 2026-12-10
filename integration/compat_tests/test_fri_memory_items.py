import asyncio
import copy
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import discord

from compat_tests.fri_actions_helpers import harness
from compat_tests.shared_helpers import (
    control_body,  # noqa: F401
    )
from compat_tests.test_gene_controls import controls_api  # noqa: F401
from fri.fri_memory_panel import EditMemory, MemoryView, allowed, memory_component


def remember(store, text='I like Minecraft', category='games', user='20', scope='public:1', revision=0):
    return store.save_chat('123', scope, user, revision, text, 'noted', 'model', 'high',
                          notes=[{'category': category, 'evidence': text}])


def source():
    return {**control_body()['source'], 'kind': 'discord_interaction'}


def test_memory_controls_bind_member_audience_and_modal_and_send_exact_evidence(monkeypatch, tmp_path):
    async def scenario():
        fri, agent, channels, _ = harness(monkeypatch, tmp_path)
        fri._connection.user = SimpleNamespace(id=99)
        state = {'enabled': True, 'revision': 2, 'entries': [
            {'id': 7, 'category': 'games', 'evidence': 'I like chess', 'expires_at': time.time()+90*86400}]}
        scope = {'guild_id': '123', 'user_id': '20', 'channel_id': '1', 'conversation_id': 'public:1'}
        interaction = Mock(spec=discord.Interaction, id=int(source()['id']), guild_id=123, channel_id=1,
            channel=channels[1], user=SimpleNamespace(id=20, display_name='friend'),
            message=SimpleNamespace(author=fri.user), response=SimpleNamespace(send_modal=AsyncMock()))
        view = MemoryView(fri, scope, state, selected=7)
        try:
            assert await view.interaction_check(interaction)  # The reply's own button: test_fri_live_buttons.py.
            wrong = copy.copy(interaction)
            wrong.user = SimpleNamespace(id=30)
            assert not await view.interaction_check(wrong)
            wrong = copy.copy(interaction)
            wrong.channel_id = 2
            assert not await view.interaction_check(wrong)
            await view.replace(interaction)
            modal = interaction.response.send_modal.await_args.args[0]
            assert isinstance(modal, EditMemory)
            modal.preference._value = 'I prefer Terraria'
            fri.api = AsyncMock(return_value={**state, 'revision': 3})
            agent.forget = Mock()
            with patch('fri.fri_memory_panel.show', new=AsyncMock()) as show:
                await modal.on_submit(interaction)
            body = fri.api.await_args.args[2]
            assert body['evidence'] == 'I prefer Terraria' and body['revision'] == 2
            assert body['source']['user_id'] == '20' and body['conversation_id'] == 'public:1'
            agent.forget.assert_called_once_with(20)
            show.assert_awaited_once()
            agent.member.return_value = None
            assert not await allowed(fri, interaction, scope)
        finally:
            await fri.close()
    asyncio.run(scenario())


def test_dm_memory_dispatch_only_admits_our_components_and_bound_modal():
    interaction = SimpleNamespace(guild_id=None, type=SimpleNamespace(value=3),
        message=SimpleNamespace(author=SimpleNamespace(id=99)),
        data={'custom_id': 'fri:memory:open:'+'a'*32})
    assert memory_component(interaction, 99)
    interaction.message.author.id = 30
    assert not memory_component(interaction, 99)
    interaction.type.value = 5
    interaction.data['custom_id'] = 'fri:memory:edit:'+'a'*32
    assert memory_component(interaction, 99)  # The registered modal independently binds its member and scope.
    interaction.data['custom_id'] = 'other:memory:edit:'+'a'*32
    assert not memory_component(interaction, 99)
