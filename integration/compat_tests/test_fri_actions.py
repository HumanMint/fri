import asyncio
import datetime as dt
import json
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import discord
import httpx
import pytest
from fastapi.testclient import TestClient

from compat_tests.fri_actions_helpers import harness as harness
from compat_tests.shared_helpers import CONTEXT, actor, event, headers
from compat_tests.test_fri_agent import finish, record
from compat_tests.test_fri_agent import setup_agent as setup_agent
from compat_tests.test_fri_chat import call_event
from fri.fri_actions import Actions
from fri.fri_chat import Chat, ChatResult
from fri.state.api import create_app

GONE = {'code': 10008, 'message': 'Unknown Message'}  # Discord's 404 for a message that's gone, as it answers it.

def test_owner_learning_endpoints_reject_other_roles_and_forged_owners(setup_agent):
    _, settings, _ = setup_agent
    client = TestClient(create_app(settings))
    for endpoint in ('overview', 'request'):
        path = '/agent/learning/'+endpoint
        for role in ('runtime', 'worker', 'deploy'):
            assert client.post(path, headers=headers(role), json=actor()).status_code == 401
        for guild, user in [('guild', 'member'), ('wrong', 'owner')]:
            assert client.post(path, headers=headers('fri'), json={
                'guild_id': guild, 'user_id': user}).status_code == 403
        assert client.post(path, headers=headers('fri'), json=actor()).status_code == 200


def test_manual_pass_keeps_budget_cursor_report_gate_and_pause(setup_agent):
    store, _, agent = setup_agent
    with store.connection() as db:
        agent.put(db, 'next_learning', time.time()+99999)
        agent.put(db, 'cursors', {'1': {'before': '150', 'done_at': 0}})
    assert agent.claim() is None
    claim = agent.claim(manual=True)
    assert claim['before'] == '150' and claim['used_today'] == 30
    assert 'blocked' in agent.claim(manual=True)
    finish(agent, claim, [record(claim)])
    with store.connection() as db:
        agent.put(db, 'manual_learning_after', 0)
    assert 'report' in agent.claim(manual=True)['blocked']
    agent.delivered(claim['id'])
    with store.connection() as db:
        agent.put(db, 'budget', {'day': 0, 'used': 360})
    assert 'allowance' in agent.claim(manual=True)['blocked']
    agent.update({'learning_enabled': False}, 1, 'owner')
    assert 'paused' in agent.claim(manual=True)['blocked']
    assert agent.overview()['daily_reserved'] == 360


def test_manual_pass_checks_new_messages_after_finishing_archive(setup_agent):
    store, _, agent = setup_agent
    with store.connection() as db:
        agent.put(db, 'cursors', {'1': {'done_at': time.time(), 'before': '1'},
                                  '2': {'done_at': 0, 'before': '20'}})
    claim = agent.claim(manual=True)
    assert claim['channel_id'] == '1' and claim['before'] is None
    assert claim['mode'] == 'recent' and int(claim['after_id']) > 1


def test_overview_uses_delivered_reports_and_respects_erasure(setup_agent):
    store, _, agent = setup_agent
    claim = agent.claim()
    finish(agent, claim, [record(claim)], summary='Friends discussed music.')
    agent.delivered(claim['id'])
    overview = agent.overview()
    assert overview['reports'][0]['delivered'] == 1
    assert 'Conversation summary: Friends discussed music.' in overview['reports'][0]['body']
    assert 'Untrusted summary:' not in overview['reports'][0]['body']
    assert overview['summaries'][0]['body'] == 'Friends discussed music.'
    store.personal_control('person', 'disable')
    assert not agent.overview()['reports'] and not agent.overview()['summaries']


def test_recent_read_is_bounded_excludes_bots_optouts_and_revalidates_sources(monkeypatch, tmp_path):
    async def scenario():
        fri, agent, _, reads = harness(monkeypatch, tmp_path)
        async def profile(channel, user):
            return {'enabled': user != 30, 'revision': 0, 'removed_at': 0}
        agent.profile.side_effect = profile
        actions = Actions(agent, 10, 999, False)
        receipt = await actions.execute({'kind': 'read_recent', 'channel_id': '1'})
        assert receipt['scanned'] == 3 and len(receipt['messages']) == 1
        assert reads[0]['limit'] == 20 and time.time()-reads[0]['after'].timestamp() < 7*86400+1
        assert receipt['personal_notes_saved'] == 0 and not receipt['images_inspected']
        assert await actions.valid()
        agent.profile.side_effect = None
        agent.profile.return_value = {'enabled': True, 'revision': 1}
        assert not await actions.valid()
        await fri.close()
    asyncio.run(scenario())


def test_owner_private_actions_and_channel_audiences_are_enforced(monkeypatch, tmp_path):
    async def scenario():
        fri, agent, channels, reads = harness(monkeypatch, tmp_path)
        fri.api = AsyncMock()
        public = Actions(agent, 10, 1, True)
        assert set(await public.available()) == {'read_recent'}
        assert 'blocked' in await public.execute({'kind': 'read_recent', 'channel_id': '2'})
        assert 'blocked' in await public.execute({'kind': 'run_learning', 'channel_id': ''})
        member = Actions(agent, 20, 999, False)
        assert 'blocked' in await member.execute({'kind': 'learning_overview', 'channel_id': ''})
        fri.api.assert_not_awaited()
        assert not reads
        owner = Actions(agent, 10, 999, False)
        assert 'learning_overview' in await owner.available()
        await owner.execute({'kind': 'read_recent', 'channel_id': '1'})
        channels[1].permissions_for = lambda _: SimpleNamespace(view_channel=False, read_message_history=False)
        assert not await owner.valid()
        await fri.close()
    asyncio.run(scenario())


def snowflake(age):
    return discord.utils.time_snowflake(dt.datetime.fromtimestamp(time.time()-age, dt.timezone.utc))


def chat_message(user, text, age):
    mid = snowflake(age)
    return SimpleNamespace(id=mid, author=SimpleNamespace(id=user, bot=user == 99, display_name=f'member {user}'),
        webhook_id=None, content=text, edited_at=None, jump_url=f'https://discord.com/channels/123/1/{mid}',
        created_at=discord.utils.snowflake_time(mid))


def catch_up_channel(channels, reads, rows):
    """Channel 1 holds rows of (user, text, age in seconds), read back like Discord's history API.

    Bot and empty rows look like Discord's. Edit or remove the returned messages to change the channel.
    """
    messages = [chat_message(*row) for row in rows]
    async def history(**kwargs):
        reads.append(kwargs)
        before = getattr(kwargs.get('before'), 'id', None)
        newest = sorted((m for m in messages if m.created_at > kwargs['after'] and (before is None or m.id < before)),
                        key=lambda m: m.id, reverse=True)
        for message in newest[:kwargs['limit']]:
            yield message

    async def fetch_message(mid):  # By its ID, as Discord answers: a 404 once it's gone.
        found = next((message for message in messages if message.id == mid), None)
        if found is None:
            raise discord.NotFound(SimpleNamespace(status=404, reason='Not Found'), GONE)
        return found
    channels[1].history = history
    channels[1].fetch_message = fetch_message
    return messages


def request(age=0, kind='message'):
    """The member's request, stamped with a real snowflake so history's before= bound applies."""
    item = event(channel=1, kind=kind, content='fri what did i miss')
    item.id = snowflake(age)
    return item


CATCH_UP = {'kind': 'read_recent', 'channel_id': '1', 'window': 'since_my_last_message'}


def test_catch_up_reads_what_others_said_since_the_speaker_left(monkeypatch, tmp_path):
    async def scenario():
        fri, agent, channels, reads = harness(monkeypatch, tmp_path)
        async def profile(channel, user):
            return {'enabled': user != 30, 'revision': 0, 'removed_at': 0}
        agent.profile.side_effect = profile
        messages = catch_up_channel(channels, reads, [
            (10, 'back', 60), (20, 'wb', 90), (99, 'now playing', 100), (20, 'ash found a modpack', 3600),
            (30, 'opted out', 3700), (40, '', 3800), (20, 'bo blamed lag', 4000), (10, 'gn', 7200),
            (20, 'said before they left', 8000)])
        actions = Actions(agent, 10, 1, True)
        offered = (await actions.available())['read_recent']
        assert 'since_my_last_message' in offered['windows']
        actions.event = request()
        receipt = await actions.execute(CATCH_UP)
        assert [row['text'] for row in receipt['messages']] == ['bo blamed lag', 'ash found a modpack', 'wb']
        assert all(set(row) == {'user_id', 'name', 'at', 'text'} for row in receipt['messages'])
        assert receipt['stopped_at'] == 'your_last_message' and receipt['window'] == 'since_my_last_message'
        assert receipt['your_last_message_at'] == messages[7].created_at.isoformat(timespec='minutes')
        assert receipt['scanned'] == 8 and not receipt['images_inspected']
        assert reads[0]['limit'] == 100 and reads[0]['before'].id == actions.event.id
        assert abs(time.time()-reads[0]['after'].timestamp()-12*3600) < 5
        assert set(actions.revisions) == {(1, 20)} and await actions.valid()
        agent.profile.side_effect = lambda channel, user: {'enabled': True, 'revision': int(user == 20)}
        assert not await actions.valid()
        await fri.close()
    asyncio.run(scenario())


def test_configured_mention_catch_up_reads_the_channel_not_nearby_context(monkeypatch, tmp_path):
    async def scenario():
        fri, agent, channels, reads = harness(monkeypatch, tmp_path)
        messages = catch_up_channel(channels, reads, [(20, 'ash found a modpack', 600), (10, 'gn', 3600)])
        actions = Actions(agent, 10, 1, True)
        actions.invitation = SimpleNamespace(outside=False, require_current=AsyncMock(),
                                             current=AsyncMock(return_value=True))
        actions.invited_context = AsyncMock(return_value={'kind': 'read_recent', 'messages': []})
        offered = (await actions.available())['read_recent']
        assert offered['limit'] == 12 and 'since_my_last_message' in offered['windows']
        await actions.execute(RECENT)
        actions.invited_context.assert_awaited_once()
        assert not reads
        receipt = await actions.execute(CATCH_UP)
        actions.invited_context.assert_awaited_once()
        assert [row['text'] for row in receipt['messages']] == ['ash found a modpack']
        assert actions.private_evidence and await actions.valid()
        actions.invitation.current.return_value = False
        assert not await actions.valid()
        # The invitation still checks out, but the message the catch-up read was deleted.
        actions.invitation.current.return_value = True
        del messages[0]
        assert not await actions.valid()
        await fri.close()
    asyncio.run(scenario())


@pytest.mark.parametrize('text', [
    'what have u been learning about our server so far? like the memes you see?',
    'go have a look around the server', 'show me what your learning passes found',
    'please run a learning pass now',
])
def test_learning_questions_are_not_settings_commands(monkeypatch, tmp_path, text):
    async def scenario():
        fri, agent, _, _ = harness(monkeypatch, tmp_path)
        fri.api = AsyncMock()
        message = SimpleNamespace(guild=None, author=SimpleNamespace(id=10), reply=AsyncMock())
        assert not await agent.owner_control(message, text)
        fri.api.assert_not_awaited()
        message.reply.assert_not_awaited()
        await fri.close()
    asyncio.run(scenario())


RECENT = {'kind': 'read_recent', 'channel_id': '1', 'window': 'recent'}


@pytest.mark.parametrize('offered,action,expected', [
    (True, RECENT, 'completed'),
    (True, {**RECENT, 'window': 'since_my_last_message'}, 'completed'),
    (False, RECENT, 'invalid_output'),
    (True, {'kind': 'read_recent', 'channel_id': '1'}, 'invalid_output'),
    (True, {**RECENT, 'window': 'everything'}, 'invalid_output'),
    (True, {'kind': 'shell', 'channel_id': '1'}, 'invalid_output'),
])
def test_action_parser_accepts_only_offered_complete_requests(offered, action, expected):
    async def scenario():
        def handler(request):  # A native tool call: its name and arguments, checked against what was offered.
            return httpx.Response(200, text='data: '+json.dumps(call_event(action['kind'],
                {k: v for k, v in action.items() if k != 'kind'}))+'\n\n')
        chat = Chat(SimpleNamespace(access_token=lambda: 'test'), httpx.MockTransport(handler))
        result = await chat.respond('look around', {**CONTEXT, 'actions': {'read_recent': {}} if offered else {}})
        assert result.status == expected
    asyncio.run(scenario())


def test_read_recent_schema_always_names_a_window():
    from fri.agent.tools.registry import TOOLS
    spec = TOOLS['read_recent']
    assert 'window' in (spec.required or tuple(spec.parameters))
    assert spec.parameters['window']['enum'] == ['recent', 'since_my_last_message', 'pins']


@pytest.mark.parametrize('outcome', ['completed', 'failed', 'second_action', 'erased'])
def test_two_stage_reply_counts_both_calls_and_keeps_only_safe_breadcrumb(monkeypatch, tmp_path, outcome):
    again = outcome == 'second_action'  # The same call again: refused, then the model is asked once more.
    async def scenario():
        fri, agent, _, _ = harness(monkeypatch, tmp_path)
        agent.extra_context = AsyncMock(return_value={})
        context = {**CONTEXT, 'revision': 0}
        calls = []
        async def api(method, path, payload=None):
            calls.append((path, payload))
            if path == '/agent/admit':
                return {'allowed': True}
            if path == '/chat/context':
                return {**context, 'revision': 1 if outcome == 'erased' and len(calls) > 2 else 0}
            return {'ok': True}
        fri.api = api
        fri.chat.respond = AsyncMock(side_effect=[
            ChatResult(status='completed', action={'kind': 'read_recent', 'channel_id': '1', 'window': 'recent'}, counters={'input_tokens': 10}),
            ChatResult(status='failed' if outcome == 'failed' else 'completed', reply='mostly music chat in the bit i checked',
                       action={'kind': 'read_recent', 'channel_id': '1', 'window': 'recent'} if again else None,
                       notes=[{'category': 'music', 'evidence': 'I love trance'}], counters={'input_tokens': 20}),
            ChatResult(status='failed', counters={'input_tokens': 30})])
        if outcome != 'erased':
            result = await fri.talk(123, 999, 10, 'look around', 'private', event=event(channel=999, content='look around'))
            await fri.record_turn(result)  # As after a successful Discord delivery.
            if outcome == 'completed':
                assert result.reply.startswith('mostly music') and result.notes == []
            else:
                assert ('step was rejected' if again else 'check completed') in result.reply
                assert 'trance' not in result.reply and not result.action
        else:
            result = await fri.talk(123, 999, 10, 'look around', 'private', event=event(channel=999, content='look around'))
            assert 'access or memory changed' in result.reply
            assert 'music' not in result.reply and 'trance' not in result.reply
        assert fri.chat.respond.await_count == 2+again
        assert 'read_recent' in fri.chat.respond.await_args.args[1]['actions']  # Another channel could be read; the same call is refused.
        assert 'work_save' not in fri.chat.respond.await_args.args[1]['actions']
        assert fri.chat.respond.await_args.args[1]['action_results'][0]['scanned'] == 3
        turns = [body for path, body in calls if path == '/chat/turn']
        if outcome != 'erased':
            assert len(turns) == 1 and turns[0]['notes'] == []
            assert ('read_recent.' if again else 'read_recent in channel 1') in turns[0]['reply']
            assert 'music' not in turns[0]['reply'] and 'trance' not in turns[0]['reply']
        else:
            assert not turns
        await asyncio.gather(*fri.usage_deliveries)  # Off the reply's path, so two may go out together, in any order.
        assert sorted(body['counters']['input_tokens'] for path, body in calls if path == '/chat/usage/report') == [10, 20, 30][:2+again]
        assert not list((tmp_path/'usage').glob('*.json'))
        await fri.close()
    asyncio.run(scenario())
