"""Round-1 witnesses for the executor and records (synthetic data only)."""

import asyncio
import datetime as dt
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import discord
import httpx
from yarl import URL

from fri import fri as runtime
from fri.fri_actions import Actions
from fri.fri_chat import Chat, ChatResult
from fri.fri_outcomes import fallback
from fri.fri_runner import run


def test_history_repeat_across_streamed_surrogate_boundaries(monkeypatch, tmp_path):
    monkeypatch.setattr(runtime, "save_receipt", Mock())
    async def scenario():
        emoji = '\U0001f642'
        high, low = '\ud83d', '\ude42'
        text = 'fri find the posts from yesterday'
        action = dict(kind='history_search', channel_id='1', query='TERM',
                      author='', after='', before='', has='', cursor='')
        reply_fields = dict(response_kind='reply', allow_closing=False, reaction=None, request_draft=None, notes=[])
        output = json.dumps(dict(**reply_fields, reply='', action=action))
        before, after = output.split('TERM')
        batches = iter([
            [before + emoji + after],
            [before + high, low + after],
            [json.dumps(dict(**reply_fields, reply='Finished.', action=None))],
        ])
        model_requests, parsed = [], []

        def provider(request):
            model_requests.append(request.content)
            events = [dict(type='response.output_text.delta', delta=part)
                      for part in next(batches)]
            events.append(dict(type='response.completed', response={}))
            return httpx.Response(200, text=''.join(
                'data: ' + json.dumps(event) + '\n\n' for event in events))

        chat = Chat(SimpleNamespace(), httpx.MockTransport(provider))
        chat.headers = AsyncMock(return_value={})
        chat.force_provider = 'chatgpt'

        async def archive(_route, *, params):
            URL(_route.url).extend_query(params)  # The same query encoding used by aiohttp.
            return {'messages': []}

        query_archive = AsyncMock(side_effect=archive)
        fri = SimpleNamespace(guild_id=123, owner_id=99, http=SimpleNamespace(request=query_archive),
                              chat=chat, user=None, agent=None, capabilities=set(), data=tmp_path,
                              get_channel=Mock(), depend=Mock(), deliver_usage=Mock())
        actions = Actions(SimpleNamespace(fri=fri, channel_guild=lambda _: 123), 20, 1, True)
        event = Mock(spec=discord.Message)
        event.id, event.content, event.author, event.webhook_id = 100, text, SimpleNamespace(id=20), None
        event.created_at = dt.datetime.now(dt.timezone.utc)
        channel = SimpleNamespace(id=1, name='general', guild=SimpleNamespace(me=object()),
                                  fetch_message=AsyncMock(return_value=event),
                                  permissions_for=lambda _: SimpleNamespace(view_channel=True, read_message_history=True))
        event.channel = channel
        actions.event, actions.message = event, text
        channels = {'1': channel}
        actions.channels = AsyncMock(return_value=channels)
        actions.summary_unchanged = AsyncMock()

        async def reply(message, context):
            result = await runtime.Fri.chat_once(fri, message, context)
            assert result.status == 'completed', result.detail
            if result.action is not None:
                parsed.append(result.action)
            return result

        fri.chat_once = reply
        context = dict(model='gpt-6-luna', effort='low', turns=[], facts=[],
                       actions={'history_search': actions.history.descriptor(channels)})
        first = await reply(text, context)
        result, receipts, _ = await run(fri, actions, text, context, first)
        assert [call['query'] for call in parsed] == [emoji, high + low]
        assert json.dumps(parsed[0], sort_keys=True) == json.dumps(parsed[1], sort_keys=True)
        assert (actions.history.pages, query_archive.await_count, len(model_requests)) == (1, 1, 2), (
            [receipt['outcome'] for receipt in receipts], result.reply)
        assert len(receipts) == 1 and result.reply == fallback(receipts)

    asyncio.run(scenario())


def test_absent_channel_id_cannot_satisfy_reference():
    from fri.agent.tools.executor import Executor
    from fri.agent.tools.records import ToolCall
    from fri.kernel.evidence import Fixed

    spec = SimpleNamespace(args={'channel_id': {'type': 'string', 'ref': 'channel'}})
    call = ToolCall('t:1', 't', Fixed(1), 'read_recent', {'channel_id': 'None'}, 'model')
    refusal = Executor('t').check(call, {'read_recent': {'channels': [{'name': 'general'}]}},
                                  frozenset(), spec)
    assert refusal is not None


def test_registered_union_type_accepts_a_valid_member_type():
    from fri.agent.tools import Effect, Scope, ToolSpec, Verify
    from fri.agent.tools.executor import Executor
    from fri.agent.tools.records import ToolCall
    from fri.kernel.evidence import Fixed

    spec = ToolSpec('test_read', 'test', {'key': {'type': ['string', 'integer']}},
                    Scope.CHANNEL, Effect.READ, Verify.NONE, None)
    call = ToolCall('t:1', 't', Fixed(1), spec.name, {'key': '1'}, 'model')
    refusal = Executor('t').check(call, {spec.name: {}}, frozenset(), spec)
    assert refusal is None


def test_completed_read_is_recorded_as_completed():
    from fri.agent.tools.executor import Executor
    from fri.agent.tools.records import ToolCall, ToolResult
    from fri.fri_outcomes import Outcome
    from fri.kernel.evidence import Fixed

    executor = Executor('t')
    call = ToolCall('t:1', 't', Fixed(1), 'read_recent', {}, 'model')
    assert executor.check(call, {'read_recent': {}}, frozenset()) is None
    result = ToolResult(call.call_id, Outcome.COMPLETED, {}, None, None, None, None)
    executor.record(call, result)
    assert executor.outcomes[executor.effect_id(call)] == Outcome.COMPLETED


def test_retired_recent_row_is_not_eligible_as_a_read_reference(monkeypatch, tmp_path):
    monkeypatch.setattr(runtime, "save_receipt", Mock())
    fence = {'invitation': SimpleNamespace(require_current=AsyncMock()), 'shown': set()}
    context = dict(recent=[{'id': '45', 'fri': True}], model='m', effort='low', fence=fence)

    async def respond(_text, sent, *, ready):
        await ready()
        assert sent['recent'] == []
        return ChatResult(reply='done', status='completed')

    agent = SimpleNamespace(saw=Mock(), retired=AsyncMock(return_value={'45'}), rechecks=Mock(),
                            channel_withdrawals=SimpleNamespace(moved=Mock(return_value=False)),
                            saved_turns=SimpleNamespace(settlements=0, withhold=Mock(return_value=set()),
                                                       dependencies=Mock(return_value=(set(), False))),
                            arrival=Mock(), withdrawn=set(), unsent=set(),
                            ledger=SimpleNamespace(composed=Mock()))
    fri = SimpleNamespace(user=None, agent=agent, chat=SimpleNamespace(respond=respond),
                          capabilities=set(), data=tmp_path, get_channel=Mock(),
                          depend=Mock(), deliver_usage=Mock())
    asyncio.run(runtime.Fri.chat_once(fri, 'hello', context))
    assert '45' not in fence.get('read_ids', set())


def test_call_attributes_the_effective_provider_as_well_as_the_model():
    from fri import fri_runner

    steps = []
    actions = SimpleNamespace(execute=AsyncMock(return_value={'messages': []}))
    fri = SimpleNamespace(chat_once=AsyncMock(return_value=ChatResult(reply='done')))
    initial = ChatResult(provider='chatgpt', model='gpt-6-luna', status='completed',
                         action=dict(kind='read_recent', window='recent', channel_id='1'))
    asyncio.run(fri_runner._run(fri, actions, 'hello', {'actions': {'read_recent': {}}}, initial,
                                {'steps': steps, 'research': None, 'active': None}))
    assert 'chatgpt' in str(steps[0][0].proposed_by)
