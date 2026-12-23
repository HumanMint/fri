"""fri #424 round 1, B1: a failover runs the turn's full checks again (Discord access, the ping, nearby messages, their
authors' privacy, Gene's checks) and rebuilds the request from what they leave, so what was taken back while the first
provider failed never reaches the second. Synthetic and offline: a mock plan transport and a stand-in Claude client."""

import asyncio
import json
import sys
from types import ModuleType, SimpleNamespace
from unittest.mock import AsyncMock, patch

import discord
import httpx
import pytest

from compat_tests.mention_helpers import environment
from compat_tests.test_fri_chat import call_event
from fri.fri_chat import Chat
from fri.state.control_store import Controls
from fri.state.gene_controls import COMMANDS
from fri.state.store import CLAUDE_SOFT_LIMIT


def live_fetch(channel, rows):
    async def fetch(mid):
        if mid not in rows:
            raise discord.NotFound(SimpleNamespace(status=404, reason='Not Found'), 'deleted')
        return rows[mid]
    channel.fetch_message.side_effect = fetch

NEARBY = 'synthetic nearby detail kept private'
REPLY = {'response_kind': 'reply', 'allow_closing': False, 'reaction': None, 'reply': 'no idea',
         'request_draft': None, 'notes': []}


def completed():
    return 'data: ' + json.dumps({'type': 'response.completed', 'response': {
        'status': 'completed', 'usage': {'input_tokens': 3, 'output_tokens': 1},
        'output': [{'type': 'message', 'content': [{'type': 'output_text', 'text': json.dumps(REPLY)}]}]}}) + '\n\n'


class APIStatusError(Exception):
    status_code = 503


def stand_in_claude(sent, fail, stop='end_turn', tools=()):
    """The anthropic SDK's stand-in (Gene's environment doesn't install it): each stream records its request, then fails
    with a 503 after `fail()` when that's set, or answers, ending on `stop` with these tool calls beside the reply."""
    class Client:
        def __init__(self, **options):
            self.beta = SimpleNamespace(messages=SimpleNamespace(stream=self.stream))

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        def stream(self, **request):
            sent.append(('claude', json.dumps(request['messages'])))

            class Stream:
                async def __aenter__(self):
                    if fail:
                        await fail()
                        raise APIStatusError('overloaded')
                    return self

                async def __aexit__(self, *exc):
                    return False

                async def __aiter__(self):
                    yield SimpleNamespace(type='message_stop')

                async def get_final_message(self):
                    return SimpleNamespace(model='claude-opus-5-5', stop_reason=stop,
                                           content=[SimpleNamespace(type='text', text=json.dumps(REPLY)), *tools],
                                           usage=SimpleNamespace(input_tokens=3, output_tokens=1,
                                                                 cache_read_input_tokens=0, cache_creation_input_tokens=0))
            return Stream()
    sdk = ModuleType('anthropic')
    sdk.AsyncAnthropic, sdk.DefaultAsyncHttpxClient, sdk.APIStatusError = Client, lambda **options: None, APIStatusError
    unrelated = type('Unrelated', (Exception,), {})
    for name in ('BadRequestError', 'AuthenticationError', 'PermissionDeniedError', 'RateLimitError',
                 'APIConnectionError'):
        setattr(sdk, name, unrelated)
    return sdk


@pytest.mark.parametrize('primary', ['chatgpt', 'claude'])
@pytest.mark.parametrize('change', ['access', 'deleted', 'memory'])
@pytest.mark.parametrize('channel_id', [1, 8])  # A channel Fri is set up in, and an outside ping.
def test_what_changes_while_the_first_provider_fails_never_reaches_the_second(monkeypatch, tmp_path, primary, change,
                                                                               channel_id):
    async def scenario():
        fri, agent, _, controller, channel, message, _, rows = environment(monkeypatch, tmp_path, channel_id=channel_id)
        fri.data = tmp_path / 'data'
        fri.capabilities = fri.capabilities | {'model-provider'}
        controller.update({'model_provider': primary}, 1, '10')  # After environment's own update.
        key = tmp_path / 'anthropic-key'
        key.write_text('fictional-key\n')
        monkeypatch.setenv('FRI_ANTHROPIC_KEY_FILE', str(key))
        nearby = message(NEARBY, user=30, age=20)
        event = message('<@99> what did they say?')
        if channel_id == 1:
            event.reference = SimpleNamespace(message_id=nearby.id, channel_id=channel_id)
        event.reply.return_value = SimpleNamespace(id=event.id + 1, content='no idea')
        live_fetch(channel, rows)
        allowed = {'member': True}
        channel.permissions_for = lambda member: (discord.Permissions.all() if getattr(member, 'allowed', True)
                                                  else discord.Permissions.none())
        channel.guild.fetch_member.side_effect = AsyncMock(side_effect=lambda user: SimpleNamespace(
            id=user, bot=user == 99, allowed=user == 99 or allowed['member']))

        async def withdraw():
            if change == 'access':  # The member who pinged loses the channel.
                allowed['member'] = False
            elif change == 'deleted':  # Before Discord's delete event reaches Fri.
                rows.pop(nearby.id)
            else:  # Its author turns memory off through Gene, from the channel Fri is set up in.
                await fri.api('POST', '/chat/memory/control', {
                    'guild_id': '123', 'user_id': '30', 'channel_id': '1', 'conversation_id': 'public:1',
                    'action': 'disable'})

        sent = []

        async def plan(request):
            sent.append(('chatgpt', request.content.decode()))
            if primary == 'chatgpt':
                await withdraw()
                return httpx.Response(503)
            return httpx.Response(200, text=completed())
        fri.chat = Chat(SimpleNamespace(access_token=lambda: 'fictional'), httpx.MockTransport(plan))
        del fri.chat_once
        monkeypatch.setitem(sys.modules, 'anthropic', stand_in_claude(sent, withdraw if primary == 'claude' else None))
        try:
            with patch('fri.fri_agent.asyncio.sleep', new=AsyncMock()):
                await agent.handle(event)
            await asyncio.gather(*fri.usage_deliveries)
            assert sent and sent[0][0] == primary and NEARBY in sent[0][1]  # The first request carried it.
            assert not any(NEARBY in body for _, body in sent[1:]), [provider for provider, _ in sent]
            assert len(sent) <= 2
        finally:
            await fri.close()
    asyncio.run(scenario())


@pytest.mark.parametrize('primary', ['chatgpt', 'claude'])
def test_a_clean_failover_reply_is_delivered_after_an_earlier_context_message_is_deleted(monkeypatch, tmp_path, primary):
    async def scenario():
        fri, agent, _, controller, channel, message, _, rows = environment(monkeypatch, tmp_path, channel_id=1)
        fri.data = tmp_path / 'data'
        fri.capabilities = fri.capabilities | {'model-provider'}
        controller.update({'model_provider': primary}, 1, '10')
        key = tmp_path / 'anthropic-key'
        key.write_text('fictional-key\n')
        monkeypatch.setenv('FRI_ANTHROPIC_KEY_FILE', str(key))
        nearby = message(NEARBY, user=30, age=20)
        event = message('fri what do you think?')
        event.reply.return_value = SimpleNamespace(id=event.id + 1, content=REPLY['reply'])
        live_fetch(channel, rows)
        sent = []

        async def withdraw():
            rows.pop(nearby.id)
            agent.unsend(channel.id, [nearby.id])

        async def plan(request):
            sent.append(('chatgpt', request.content.decode()))
            if primary == 'chatgpt':
                await withdraw()
                return httpx.Response(503)
            return httpx.Response(200, text=completed())

        fri.chat = Chat(SimpleNamespace(access_token=lambda: 'fictional'), httpx.MockTransport(plan))
        del fri.chat_once
        monkeypatch.setitem(sys.modules, 'anthropic', stand_in_claude(sent, withdraw if primary == 'claude' else None))
        try:
            with patch('fri.fri_agent.asyncio.sleep', new=AsyncMock()):
                await agent.handle(nearby)
                await agent.handle(event)
            await asyncio.gather(*fri.usage_deliveries)
            first, second = sent
            assert first[0] == primary and NEARBY in first[1]
            assert second[0] != primary and NEARBY not in second[1]
            assert event.reply.await_args.args[0] == REPLY['reply']
        finally:
            await fri.close()
    asyncio.run(scenario())


@pytest.mark.parametrize('failover', [False, True])
def test_new_install_uses_claude_first_and_chatgpt_as_fallback(monkeypatch, tmp_path, failover):
    async def scenario():
        fri, agent, _, controller, channel, message, _, rows = environment(
            monkeypatch, tmp_path, channel_id=1, provider=None)
        fri.data = tmp_path / 'data'
        fri.capabilities = fri.capabilities | {'model-provider'}
        assert controller.state()['provider'] == 'claude'
        key = tmp_path / 'anthropic-key'
        key.write_text('fictional-key\n')
        monkeypatch.setenv('FRI_ANTHROPIC_KEY_FILE', str(key))
        event = message('fri what do you think?')
        event.reply.return_value = SimpleNamespace(id=event.id + 1, content=REPLY['reply'])
        live_fetch(channel, rows)
        sent = []

        async def plan(request):
            sent.append(('chatgpt', request.content.decode()))
            return httpx.Response(200, text=completed())

        async def unavailable():
            pass  # The stand-in emits an overload response after this callback.

        fri.chat = Chat(SimpleNamespace(access_token=lambda: 'fictional'), httpx.MockTransport(plan))
        del fri.chat_once
        monkeypatch.setitem(sys.modules, 'anthropic', stand_in_claude(sent, unavailable if failover else None))
        try:
            with patch('fri.fri_agent.asyncio.sleep', new=AsyncMock()):
                await agent.handle(event)
            await asyncio.gather(*fri.usage_deliveries)
            assert [provider for provider, _ in sent] == (['claude', 'chatgpt'] if failover else ['claude'])
            assert event.reply.await_args.args[0] == REPLY['reply']
        finally:
            await fri.close()
    asyncio.run(scenario())


PINS = SimpleNamespace(type='tool_use', id='toolu_1', name='read_recent', input={'channel_id': '1', 'window': 'pins'})


@pytest.mark.parametrize('stop,tools,saved,ran', [
    ('schema_enforcement_failed', (PINS,), 0, False),
    ('end_turn', (), 1, False), ('tool_use', (PINS,), None, True)])  # The same turn does save, and does run the tool.
def test_a_reply_that_failed_its_schema_saves_no_turn_and_runs_no_tool(monkeypatch, tmp_path, stop, tools, saved, ran):
    async def scenario():
        fri, agent, store, controller, channel, message, _, rows = environment(monkeypatch, tmp_path, channel_id=1)
        fri.data = tmp_path / 'data'
        fri.capabilities = fri.capabilities | {'model-provider'}
        controller.update({'model_provider': 'claude'}, 1, '10')
        key = tmp_path / 'anthropic-key'
        key.write_text('fictional-key\n')
        monkeypatch.setenv('FRI_ANTHROPIC_KEY_FILE', str(key))
        event = message('fri what is pinned here?')
        event.reply.return_value = SimpleNamespace(id=event.id + 1, content=REPLY['reply'])
        live_fetch(channel, rows)
        sent = []

        async def plan(request):
            sent.append(('chatgpt', request.content.decode()))
            return httpx.Response(200, text=completed())

        fri.chat = Chat(SimpleNamespace(access_token=lambda: 'fictional'), httpx.MockTransport(plan))
        del fri.chat_once
        monkeypatch.setitem(sys.modules, 'anthropic', stand_in_claude(sent, None, stop, tools))
        execute = AsyncMock(return_value={'kind': 'read_recent', 'messages': []})
        monkeypatch.setattr('fri.fri_actions.Actions.execute', execute)
        try:
            with patch('fri.fri_agent.asyncio.sleep', new=AsyncMock()):
                await agent.handle(event)
            await asyncio.gather(*fri.usage_deliveries)
            assert bool(execute.await_count) is ran
            if saved is not None:
                assert [provider for provider, _ in sent] == ['claude']
                with store.connection() as db:
                    assert db.execute('SELECT count(*) FROM chat_turns').fetchone()[0] == saved
                assert (REPLY['reply'] in str(event.reply.await_args)) is bool(saved)
        finally:
            await fri.close()
    asyncio.run(scenario())


@pytest.mark.parametrize('channel_id,text', [(1, 'fri what do you think?'), (1, '<@99> what do you think?'),
                                           (8, '<@99> what do you think?')])
def test_the_real_controllers_spend_guard_blocks_claude_when_the_plan_fails(monkeypatch, tmp_path, channel_id, text):
    async def scenario():
        fri, agent, store, controller, channel, message, _, rows = environment(monkeypatch, tmp_path, channel_id=channel_id)
        fri.data = tmp_path / 'data'
        fri.capabilities = fri.capabilities | {'model-provider'}
        controller.update({'model_provider': 'claude'}, 1, '10')
        store.add_chat_usage('x'*32, 'claude-opus-5-5', 'high', 'completed', {}, provider='claude',
                             cost_micros=CLAUDE_SOFT_LIMIT)
        key = tmp_path / 'anthropic-key'
        key.write_text('fictional-key\n')
        monkeypatch.setenv('FRI_ANTHROPIC_KEY_FILE', str(key))
        event = message(text)
        live_fetch(channel, rows)
        sent = []

        async def plan(request):
            sent.append(('chatgpt', request.content.decode()))
            return httpx.Response(503)

        fri.chat = Chat(SimpleNamespace(access_token=lambda: 'fictional'), httpx.MockTransport(plan))
        del fri.chat_once
        monkeypatch.setitem(sys.modules, 'anthropic', stand_in_claude(sent, fail=None))
        try:
            with patch('fri.fri_agent.asyncio.sleep', new=AsyncMock()):
                await agent.handle(event)
            await asyncio.gather(*fri.usage_deliveries)
            assert [provider for provider, _ in sent] == ['chatgpt']
        finally:
            await fri.close()
    asyncio.run(scenario())


def test_a_provider_taking_over_mid_turn_keeps_the_turn_and_runs_nothing_twice(monkeypatch, tmp_path):
    async def scenario():
        fri, agent, store, controller, channel, message, _, rows = environment(monkeypatch, tmp_path, channel_id=1, provider='claude')
        fri.data = tmp_path / 'data'
        fri.capabilities = fri.capabilities | {'model-provider'}
        key = tmp_path / 'anthropic-key'
        key.write_text('fictional-key\n')
        monkeypatch.setenv('FRI_ANTHROPIC_KEY_FILE', str(key))
        event = message('fri skip this and play Dreams')
        event.reply.return_value = SimpleNamespace(id=event.id + 1, content=REPLY['reply'])
        live_fetch(channel, rows)
        controls, sent, ran, asked = Controls(store), [], [], fri.api
        controls.poll(list(COMMANDS))

        async def overloaded():
            pass

        async def api(method, path, payload=None):
            result = await asked(method, path, payload)
            while path == '/controls' and (claim := controls.poll(list(COMMANDS))):
                ran.append((claim['action'], claim['turn']))
                controls.finish(claim['id'], claim['lease'], {'output': 'Skipped' if claim['action'] == 'skip' else 'Track Enqueued'})
                monkeypatch.setitem(sys.modules, 'anthropic', stand_in_claude(sent, overloaded))  # Claude fails from here on.
            return result
        fri.api = api
        calls = [('gene_command', {'action': 'play', 'argument': 'Dreams'})]

        async def plan(request):
            sent.append(('chatgpt', request.content.decode()))
            return httpx.Response(200, text='data: ' + json.dumps(call_event(*calls.pop())) + '\n\n' if calls else completed())
        fri.chat = Chat(SimpleNamespace(access_token=lambda: 'fictional'), httpx.MockTransport(plan))
        del fri.chat_once
        skip = SimpleNamespace(type='tool_use', id='toolu_1', name='gene_command', input={'action': 'skip', 'argument': ''})
        monkeypatch.setitem(sys.modules, 'anthropic', stand_in_claude(sent, None, 'tool_use', (skip,)))
        try:
            with patch('fri.fri_agent.asyncio.sleep', new=AsyncMock()):
                await agent.handle(event)
            await asyncio.gather(*fri.usage_deliveries)
            assert [provider for provider, _ in sent][:3] == ['claude', 'claude', 'chatgpt']
            assert [action for action, _ in ran] == ['skip', 'play'] and len({turn for _, turn in ran}) == 1 and ran[0][1]
            assert event.reply.await_args.args[0] == REPLY['reply']
        finally:
            await fri.close()
    asyncio.run(scenario())
