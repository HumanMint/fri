import copy
import datetime as dt
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import discord
import pytest
from fastapi.testclient import TestClient

from compat_tests.shared_helpers import headers
from compat_tests.test_fri_learning import HistoryChannel, dm_owner
from fri import fri as runtime
from fri.fri_agent import ERASED, Agent
from fri.fri_errors import ControllerRejected
from fri.fri_notices import notice_text
from fri.panels import PrivatePanels
from fri.state.api import create_app
from fri.state.fri_agent_store import AgentStore

MARKER = 'synthetic-private-marker'  # Synthetic words the edit took back.


def model(fri, tmp_path, respond):
    """Fri's own model call, with only the model replaced: `respond(text, context, ready)` runs its last checks."""
    from fri.fri import Fri
    fri.data = tmp_path
    fri.flush_usage = AsyncMock()
    async def signed_in(text, context, ready=None):
        return await respond(text, context, ready)
    async def call(text, context):
        return await Fri.chat_once(fri, text, context)
    fri.chat = SimpleNamespace(respond=signed_in)
    fri.chat_once = AsyncMock(side_effect=call)


async def edit(fri, rows, item, text):
    current = copy.copy(item)
    current.content = text
    current.edited_at = discord.utils.utcnow()
    current.reply = AsyncMock(return_value=SimpleNamespace(id=item.id+100, content='okay', edit=AsyncMock()))
    rows[item.id] = current
    await fri.on_raw_message_edit(SimpleNamespace(channel_id=item.channel.id, message=current))
    return current


def panel(fri):
    """Member 20's /fri chat, submitted in the workshop: a real interaction's shape, its panel edits recorded."""
    fri.private_panels = PrivatePanels()
    interaction = Mock(spec=discord.Interaction)
    interaction.id = discord.utils.time_snowflake(dt.datetime.now(dt.timezone.utc))
    interaction.user = SimpleNamespace(id=20, display_name='member 20')
    interaction.guild_id, interaction.channel_id = 123, 456
    interaction.response = SimpleNamespace(is_done=lambda: True)
    interaction.message = SimpleNamespace(id=1234, flags=SimpleNamespace(ephemeral=True))
    interaction.edit_original_response = AsyncMock(return_value=SimpleNamespace(id=1234))
    interaction.delete_original_response = AsyncMock()
    return interaction


def shown(interaction):
    """What the panel showed last: its text, or its card's."""
    kwargs = interaction.edit_original_response.await_args.kwargs
    return kwargs['content'] or ' '.join(embed.description or '' for embed in kwargs['embeds'])


def skipped():
    """The panel's line for a turn that stopped (looked up here, after what each test checks first)."""
    return notice_text(runtime.PANEL_SKIPPED)


def batch(learning, monkeypatch, older=False):  # noqa: F811 (the fixture's value)
    """Members 11 and 14 each with a public message in channel 1, a learning pass over them, the real fenced model call
    (Agent.run) with the summary request captured, and what the pass finished with. A pass sends only once Gene says
    which of its messages it knows were withdrawn (learning-withdrawals, fri #335), so this needs a controller that
    can; `older`: as one that can't, whatever this one offers."""
    clock, store, settings, scheduler = learning
    settings = replace(settings, agent_history_channels='1')
    scheduler = AgentStore(store, settings)
    channel = HistoryChannel()
    first, second = channel.add(clock[0]-100, user=11), channel.add(clock[0]-90, user=14, text='I like chess')
    client = TestClient(create_app(settings))
    offered = set(client.get('/fri/contract', headers=headers('fri')).json()['capabilities']) & {LEARNING_WITHDRAWALS}
    if not offered and not older:
        pytest.skip('needs a controller offering '+LEARNING_WITHDRAWALS)
    finishes, asked, signing = [], [], []

    async def api(method, path, payload=None):
        response = client.request(method, path, json=payload, headers=headers('fri'))
        if response.status_code >= 400:
            raise ControllerRejected(response.text, response.status_code)
        if path.endswith('/finish'):
            finishes.append(payload)
        return response.json()

    fri = SimpleNamespace(owner_id=10, guild_id=123, workshop_id=456, api=api, capabilities=frozenset(
                              () if older else offered),
                          get_channel=lambda _: channel, get_user=lambda _: dm_owner(), deliver_usage=Mock())
    agent = Agent(fri)
    agent.state = {**scheduler.state(), 'model_provider': 'chatgpt'}
    agent.member = AsyncMock(return_value=SimpleNamespace(roles=[SimpleNamespace(id=90)]))
    agent.profile = AsyncMock(side_effect=lambda channel, user: scheduler.context(str(channel), str(user)))
    agent.record = AsyncMock()

    async def sign_in():
        for hook in signing:
            hook()
        return {}

    fri.chat = SimpleNamespace(headers=sign_in)

    async def analyze(chat, instruction, data, model, effort, schema, *, ready=None, provider_config=None, **kwargs):
        if ready is not None:
            await chat.headers()  # Routed attempts check current access after their own sign-in.
            if not await ready((provider_config or {}).get('provider', 'chatgpt')):
                return {}, {}, ERASED
        asked.append(data)
        return {'summary': 'Music chat.', 'notes': []}, {'input_tokens': 20, 'output_tokens': 5}, 'completed'

    monkeypatch.setattr('fri.fri_agent.analyze', analyze)
    return agent, store, (str(first), str(second)), finishes, asked, signing


LEARNING_WITHDRAWALS = 'learning-withdrawals'  # Gene says which messages a pass holds it knows were withdrawn.

DEPENDENCY_MARKER = 'synthetic-quoted-marker'
ERASURE_MARKER = 'thirty-oud-marker'
VOICE = ' '.join(['keep it dry and short.'] * 40) + ' and say ' + ERASURE_MARKER + ' sometimes.'
DM_SCOPE = {'guild_id': '123', 'user_id': '20', 'channel_id': '456', 'conversation_id': 'private:900'}


def edits(interaction, words):
    """How many of the panel's edits carried these words."""
    return sum(words in ' '.join(embed.description or '' for embed in call.kwargs.get('embeds') or [])
               for call in interaction.edit_original_response.await_args_list)


listed = edits


def click():
    """A Next or Back click on the preview, its own checks passed."""
    return SimpleNamespace(response=SimpleNamespace(edit_message=AsyncMock()))


def dm_panel(fri):
    """Member 20's My memory in their DM with Fri, its panel edits recorded."""
    fri.private_panels = PrivatePanels()
    interaction = Mock(spec=discord.Interaction)
    interaction.id = discord.utils.time_snowflake(dt.datetime.now(dt.timezone.utc))
    interaction.user = SimpleNamespace(id=20, display_name='friend')
    interaction.guild_id, interaction.channel_id = None, 900
    interaction.response = SimpleNamespace(is_done=lambda: True)
    interaction.message = SimpleNamespace(id=1234, flags=SimpleNamespace(ephemeral=True))
    interaction.edit_original_response = AsyncMock(return_value=SimpleNamespace(id=1234))
    interaction.delete_original_response = AsyncMock()
    return interaction
