import asyncio
import itertools
from contextlib import asynccontextmanager, nullcontext
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import discord
import pytest
from fastapi.testclient import TestClient

from compat_tests.fri_actions_helpers import harness
from compat_tests.mention_helpers import environment
from compat_tests.panel_helpers import model, panel, shown
from compat_tests.shared_helpers import CONTEXT, event, headers
from compat_tests.test_fri_agent import setup_agent as setup_agent
from fri import feedback as commands
from fri.fri_actions import Actions
from fri.fri_agent import ERASED, BehaviorPreview
from fri.fri_chat import ChatResult
from fri.state.api import create_app
from fri.state.fri_agent_store import DEFAULTS


def test_voice_clarification_prepares_settings_without_a_feature_job(monkeypatch, tmp_path):
    async def scenario():
        fri, agent, _, _ = harness(monkeypatch, tmp_path)
        agent.extra_context = AsyncMock(return_value={})
        calls = []
        async def api(method, path, payload=None):
            calls.append((path, payload))
            if path == '/agent/admit':
                return {'allowed': True}
            if path == '/chat/context':
                return {**CONTEXT, 'revision': 0}
            if path == '/agent/state':
                return agent.state
            return {'ok': True}
        fri.api = api
        fri.chat.respond = AsyncMock(return_value=ChatResult(status='completed',
            action={'kind': 'preview_voice', 'voice_notes': 'Sharper dry humor. Keep replies brief.'}))
        result = await fri.talk(123, 999, 10, 'sharper to start', 'private',
                               event=event(channel=999, guild=None, content='sharper to start'))
        await fri.record_turn(result)  # As after the preview is shown.
        assert result.settings_preview == {'changes': {'voice_notes': 'Sharper dry humor. Keep replies brief.'}, 'version': 0}
        assert result.draft is None and result.notes == []
        assert not any(path.startswith('/requests') or path == '/agent/settings' for path, _ in calls)
        assert fri.chat.respond.await_count == 1
        saved = next(payload for path, payload in calls if path == '/chat/turn')
        assert saved['source']['user_id'] == '10' and 'Nothing is saved' in saved['reply']
        await fri.close()
    asyncio.run(scenario())


def test_preview_action_rechecks_owner_version_and_blocks_secrets(monkeypatch, tmp_path):
    async def scenario():
        fri, agent, _, _ = harness(monkeypatch, tmp_path)
        action = {'kind': 'preview_voice', 'voice_notes': 'Sharper sarcasm.'}
        fri.api = AsyncMock(return_value={**agent.state, 'version': 1})
        for user, public, channel in ((20, False, 999), (10, True, 1)):
            actions = Actions(agent, user, channel, public)
            assert 'preview_voice' not in await actions.available()
            assert 'blocked' in await actions.execute(action)
        fri.api.assert_not_awaited()
        owner = Actions(agent, 10, 999, False)
        assert 'preview_voice' in await owner.available()
        assert 'blocked' in await owner.execute(action)
        assert 'blocked' in await owner.execute({**action, 'voice_notes': 'token=secret123456789'})
        assert not any(call.args[0] == 'POST' for call in fri.api.await_args_list)
        await fri.close()
    asyncio.run(scenario())


@pytest.fixture(autouse=True)
def signed_in(monkeypatch):
    async def headers(self):
        return {'Authorization': 'Bearer test'}
    monkeypatch.setattr('fri.fri_chat.Chat.headers', headers)


def gate(monkeypatch, answer='settings_change', status='completed'):
    """Stands in for the cheap settings check; the Sol settings call stays on agent.run."""
    calls = []
    async def analyze(chat, instruction, data, model, effort, schema, **kwargs):
        calls.append({'data': data, 'model': model, 'effort': effort, 'answers': schema['properties']['answer']['enum']})
        return ({'answer': answer} if status == 'completed' else {}), {'input_tokens': 40}, status
    monkeypatch.setattr('fri.fri_agent.analyze', analyze)
    return calls


MESSAGE_IDS = itertools.count(1000)


def owner_message():
    return SimpleNamespace(id=next(MESSAGE_IDS), guild=None, author=SimpleNamespace(id=10), reply=AsyncMock(),
                           channel=Mock(spec=discord.DMChannel, guild=None, id=3, recipient=SimpleNamespace(id=10), typing=Mock(side_effect=nullcontext)))


@pytest.mark.parametrize('text', ["you'd be a terrible model lol", 'make a meme about bob',
                                  'i need to learn python, can you help me set up a project'])
def test_owner_chat_with_settings_words_skips_the_sol_settings_call(monkeypatch, tmp_path, text):
    async def scenario():
        fri, agent, _, _ = harness(monkeypatch, tmp_path)
        fri.api = AsyncMock(return_value=agent.state)
        calls = gate(monkeypatch, answer='other')
        agent.run = AsyncMock()
        agent.record = AsyncMock()
        message = owner_message()
        assert not await agent.owner_control(message, text)
        agent.run.assert_not_awaited()
        message.reply.assert_not_awaited()
        message.channel.typing.assert_not_called()  # The normal reply path shows its own typing.
        # Only the owner's words go to the attention model, never settings, notes or ranges.
        assert calls == [{'data': {'message': text}, 'model': 'gpt-6-luna', 'effort': 'low',
                          'answers': ['settings_change', 'other']}]
        agent.record.assert_awaited_once_with('owner_settings', 'gpt-6-luna', 'low', {'input_tokens': 40}, 'completed',
                                              deliver=False)
        await fri.close()
    asyncio.run(scenario())


@pytest.mark.parametrize('status', ['completed', 'failed'])
def test_settings_request_or_failed_check_still_reaches_the_sol_preview(monkeypatch, tmp_path, status):
    async def scenario():
        fri, agent, _, _ = harness(monkeypatch, tmp_path)
        fri.api = AsyncMock(return_value={**agent.state, 'config': {**DEFAULTS, 'enabled': True}, 'version': 3})
        calls = gate(monkeypatch, status=status)  # A failed check keeps the old path rather than losing the control.
        agent.record = AsyncMock()
        agent.run = AsyncMock(return_value=({'explanation': '', 'changes': [
            {'key': 'heartbeat_seconds', 'json_value': '600'}]}, {}, 'completed'))
        message = owner_message()
        assert await agent.owner_control(message, 'set heartbeat to 10 minutes')
        kwargs = agent.run.await_args.kwargs
        assert len(calls) == 1 and (kwargs['model'], kwargs['effort']) == ('gpt-6.2-sol', 'high')
        message.channel.typing.assert_called_once()
        assert message.reply.await_args.kwargs['view'].changes == {'heartbeat_seconds': 600}
        await fri.close()
    asyncio.run(scenario())


@pytest.mark.parametrize('answer', ['other', 'settings_change'])
def test_busy_settings_preview_no_longer_swallows_ordinary_owner_chat(monkeypatch, tmp_path, answer):
    async def scenario():
        fri, agent, _, _ = harness(monkeypatch, tmp_path)
        fri.api = AsyncMock(return_value=agent.state)
        gate(monkeypatch, answer=answer)
        agent.record = AsyncMock()
        agent.run = AsyncMock()
        agent.control_queue.append(1)  # An earlier preview is being prepared.
        message = owner_message()
        handled = await agent.owner_control(message, 'you sound like an outdated model')
        agent.run.assert_not_awaited()
        if answer == 'other':
            assert not handled and not message.reply.await_count  # Answered by the normal path instead.
        else:
            assert handled and 'one settings preview at a time' in message.reply.await_args.args[0]
        assert agent.control_queue == [1]
        await fri.close()
    asyncio.run(scenario())


def erase(agent, how):
    if how == 'forget me':
        agent.forget(10, erased=True)
    else:  # The panel, Gene or Red: only the privacy revision moves.
        agent.profile.return_value = {'enabled': True, 'revision': 1, 'summary': ''}


@pytest.mark.parametrize('how', ['forget me', 'panel'])
@pytest.mark.parametrize('when', ['chat check', 'settings check', 'busy', 'slot wait', 'settings call'])
def test_an_owner_line_erased_while_it_waits_gets_no_reply_or_preview(monkeypatch, tmp_path, how, when):
    async def scenario():
        fri, agent, _, _ = harness(monkeypatch, tmp_path)
        fri.api = AsyncMock(return_value={**agent.state, 'config': {**DEFAULTS, 'enabled': True}, 'version': 3})
        agent.record = AsyncMock()
        agent.control_queue.extend([1] if when == 'busy' else [])
        sol = []
        async def analyze(chat, instruction, data, model, effort, schema, **kwargs):
            if 'answer' in schema['properties']:  # The cheap check.
                if when in ('chat check', 'settings check', 'busy'):
                    erase(agent, how)
                return {'answer': 'other' if when == 'chat check' else 'settings_change'}, {}, 'completed'
            sol.append(model)
            if when == 'settings call':
                erase(agent, how)
            return {'explanation': '', 'changes': [{'key': 'heartbeat_seconds', 'json_value': '600'}]}, {}, 'completed'
        monkeypatch.setattr('fri.fri_agent.analyze', analyze)
        typing = asyncio.Event()
        @asynccontextmanager
        async def typed():
            typing.set()
            yield
        message = owner_message()
        message.channel.typing = typed
        text = 'you sound like an outdated model' if when == 'chat check' else 'set heartbeat to 10 minutes'
        if when == 'slot wait':
            await agent.slots.acquire()  # A background investigation holds the model slot.
            task = asyncio.create_task(agent.owner_control(message, text))
            await typing.wait()  # Now queued behind it.
            erase(agent, how)
            agent.slots.release()
            assert await task == ERASED
        else:
            assert await agent.owner_control(message, text) == ERASED
        message.reply.assert_not_awaited()  # No preview, busy note or error about the erased line.
        assert sol == (['gpt-6.2-sol'] if when == 'settings call' else [])
        assert agent.control_queue == ([1] if when == 'busy' else [])
        await fri.close()
    asyncio.run(scenario())


def test_direct_tone_preview_keeps_original_version_during_background_refresh(monkeypatch, tmp_path):
    async def scenario():
        fri, agent, _, _ = harness(monkeypatch, tmp_path)
        initial = {**agent.state, 'config': {**DEFAULTS, 'enabled': True}, 'version': 7}
        fri.api = AsyncMock(return_value=initial)
        gate(monkeypatch)
        agent.record = AsyncMock()
        async def prepare(*args, **kwargs):
            agent.state = {**initial, 'version': 8, 'config': {**DEFAULTS, 'enabled': True, 'voice_notes': 'Newer preference.'}}
            return {'changes': [{'key': 'voice_notes', 'json_value': '"Sharper dry humor."'}]}, {}, 'completed'
        agent.run = AsyncMock(side_effect=prepare)
        message = owner_message()
        assert await agent.owner_control(message, 'i want to tune your sarcasm and tone down the assistant tone')
        sent = message.reply.await_args
        assert 'Sharper dry humor.' in sent.args[0] and '```' not in sent.args[0]
        assert sent.kwargs['view'].version == 7
        assert not any(call.args[0] == 'POST' for call in fri.api.await_args_list)
        await fri.close()
    asyncio.run(scenario())


@pytest.mark.parametrize('stale', [False, True])
def test_apply_requires_full_preview_and_exact_settings_version(setup_agent, stale):
    async def scenario():
        store, settings, agent_store = setup_agent
        client = TestClient(create_app(settings))
        async def api(method, path, payload):
            response = client.request(method, path, headers=headers('fri'), json=payload)
            if response.status_code != 200:
                raise commands.UserFeedbackCheckFailure(response.json()['detail'])
            return response.json()
        agent = SimpleNamespace(fri=SimpleNamespace(owner_id='owner', guild_id='guild',
            user=SimpleNamespace(id='fri'), api=AsyncMock(side_effect=api)), member=AsyncMock(return_value=object()),
            identity=lambda user: {'guild_id': 'guild', 'user_id': user})
        changes = {'voice_notes': ('Keep it dry and brief. '*55).strip()}
        view = BehaviorPreview(agent, changes, 1)
        interaction = SimpleNamespace(user=SimpleNamespace(id='owner'), guild_id=None,
            message=SimpleNamespace(author=SimpleNamespace(id='fri')),
            response=SimpleNamespace(defer=AsyncMock(), edit_message=AsyncMock()), edit_original_response=AsyncMock())
        await view.apply(interaction)
        agent.fri.api.assert_not_awaited()
        while view.next_button.disabled is False:
            await view.next(interaction)
        if stale:
            agent_store.update({'voice_notes': 'Newer owner preference.'}, 1, 'owner')
        await view.apply(interaction)
        current = agent_store.state()
        assert current['config']['voice_notes'] == ('Newer owner preference.' if stale else changes['voice_notes'])
        assert current['version'] == 2
        assert not store.recent('guild')
        assert interaction.edit_original_response.await_args.kwargs['view'] is None
        if stale:
            assert 'fresh preview' in interaction.edit_original_response.await_args.kwargs['content']
    asyncio.run(scenario())


def test_the_owners_settings_preview_takes_its_buttons_off_when_it_times_out(monkeypatch, tmp_path):
    """fri #176: the preview's view knows the reply it went out on, so a timeout can take its buttons off."""
    async def scenario():
        fri, agent, _, _ = harness(monkeypatch, tmp_path)
        fri.api = AsyncMock(return_value={**agent.state, 'config': {**DEFAULTS, 'enabled': True}, 'version': 3})
        gate(monkeypatch)
        agent.record = AsyncMock()
        agent.run = AsyncMock(return_value=(
            {'explanation': '', 'changes': [{'key': 'heartbeat_seconds', 'json_value': '600'}]}, {}, 'completed'))
        message = owner_message()
        sent = message.reply.return_value = SimpleNamespace(id=message.id+1, edit=AsyncMock())
        assert await agent.owner_control(message, 'set heartbeat to 10 minutes') is True
        view = message.reply.await_args.kwargs['view']
        assert isinstance(view, BehaviorPreview) and view.message is sent
        await view.on_timeout()
        sent.edit.assert_awaited_once_with(view=None)
        await fri.close()
    asyncio.run(scenario())


@pytest.mark.parametrize('acted', [True, False], ids=['after an action', 'alone'])
def test_the_panels_voice_settings_card_shows_the_earlier_actions_above_it(monkeypatch, tmp_path, acted):
    """No action runs in the panel today (each needs a message), so the offer and the action are stood in for."""
    async def scenario():
        fri, *_ = environment(monkeypatch, tmp_path, channel_id=1)
        interaction = panel(fri)
        interaction.user.id = 10
        steps = [{'kind': 'preview_voice', 'voice_notes': 'dry and brief'}]
        if acted:
            steps.insert(0, {'kind': 'gene_command', 'action': 'skip', 'argument': ''})

        async def respond(text, context, ready):
            await ready()
            return ChatResult(status='completed', action=steps.pop(0))

        async def execute(self, action):
            if action['kind'] == 'gene_command':
                return {'output': 'Skipped'}
            return {'settings_preview': {'changes': {'voice_notes': action['voice_notes']}, 'version': 0}}
        monkeypatch.setattr(Actions, 'available', AsyncMock(return_value={'gene_command': {}, 'preview_voice': {}}))
        monkeypatch.setattr(Actions, 'execute', execute)
        model(fri, tmp_path, respond)
        try:
            await fri.chat_interaction(interaction, 'skip this and sound dry and brief')
            assert shown(interaction) == ('skip: gene returned:\nSkipped\n' if acted else '')+(
                '**Review Fri’s settings**\n\nVoice and personality:\ndry and brief\n\nNothing saved yet. Apply changes these settings only.')
        finally:
            await fri.close()
    asyncio.run(scenario())
