"""A message withdrawn (edited, deleted, or its author forgotten) while Fri handles it leaves every model
request from then on: attention after its last reads, later turns after an outage, and a turn that
already copied the live view."""
import asyncio
import copy
import datetime as dt
import json
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import discord
import httpx
import pytest

from compat_tests.mention_helpers import environment
from compat_tests.test_fri_chat import response_event
from fri.feedback import UserFeedbackCheckFailure
from fri.fri_agent import Agent
from fri.fri_chat import Chat
from fri.fri_mentions import Invitation

MARKER = 'lavender-bicycle-private'


def model(fri, requests, *, attention=False, failures=0):
    def handler(request):
        requests.append(json.loads(request.content))
        if len(requests) <= failures:  # The model is down.
            return httpx.Response(503)
        result = ({'action': 'quiet', 'source_id': '', 'reason': ''} if attention else
                  {'reply': 'okay', 'request_draft': None})
        return httpx.Response(200, text='data: ' + json.dumps(response_event(content=json.dumps(result))) + '\n\n')

    fri.api = getattr(fri, 'api', None) or AsyncMock(return_value={'ok': True})
    fri.chat = Chat(SimpleNamespace(access_token=lambda: 'synthetic-review'), httpx.MockTransport(handler))
    fri.chat.headers = AsyncMock(return_value={'Authorization': 'Bearer synthetic-review'})


def cache(agent, channel, event):
    agent.recent[channel.id].append({'id': str(event.id), 'user_id': str(event.author.id),
        'name': 'member', 'text': event.content, 'at': time.time(), 'revision': 0, 'gene_error': False})


class Waits:
    """Attention's slot and sign-in, either of which can hold its batch back: `during` holds the named one
    while a change lands, then lets attention go on."""

    def __init__(self, agent, fri):
        self.held, self.waiting, self.release = None, asyncio.Event(), asyncio.Event()
        signin, waits = fri.chat.headers, self

        class Slot(asyncio.Semaphore):
            async def acquire(self):
                if waits.held == 'slot':
                    await waits.wait()
                return await super().acquire()

        async def headers():
            if waits.held == 'sign-in':
                await waits.wait()
            return await signin()

        agent.slots, fri.chat.headers = Slot(1), headers

    async def wait(self):
        self.held = None
        self.waiting.set()
        await self.release.wait()

    async def during(self, held, attend, change):
        self.held = held
        self.waiting.clear()
        self.release.clear()
        task = asyncio.create_task(attend())
        await asyncio.wait_for(self.waiting.wait(), 2)
        if asyncio.iscoroutine(changed := change()):  # A Discord event's handler, say.
            await changed
        self.release.set()
        await asyncio.wait_for(task, 2)


@pytest.mark.parametrize('wait', ['slot', 'sign-in'])
def test_attention_never_sends_a_question_deleted_while_it_waited(wait):
    # fri#50: the question is deleted after attention picked it up, before its model request.
    async def scenario():
        channel = SimpleNamespace(id=456)
        requests = []
        fri = SimpleNamespace(owner_id=10, guild_id=123, workshop_id=456, get_channel=lambda _: channel)
        model(fri, requests, attention=True)
        agent = Agent(fri)
        agent.record = AsyncMock()
        agent.profile = AsyncMock(return_value={'enabled': True, 'revision': 0})
        cache(agent, channel, SimpleNamespace(id=100, author=SimpleNamespace(id=11), content=MARKER+' anyone?'))
        await Waits(agent, fri).during(wait, agent.attend, lambda: agent.unsend(456, [100]))
        assert not requests
    asyncio.run(scenario())


def test_a_turn_that_copied_the_live_view_drops_a_row_withdrawn_during_signin(monkeypatch, tmp_path):
    async def scenario():
        fri, agent, _, _, channel, message, _, rows = environment(monkeypatch, tmp_path, channel_id=1)
        fri.data = tmp_path
        earlier = message('fri help with '+MARKER)
        cache(agent, channel, earlier)
        later = message('fri can you help me with this?', user=30)
        requests = []
        model(fri, requests)
        fri.chat_once = type(fri).chat_once.__get__(fri)

        async def headers():
            current = copy.copy(earlier)
            current.content, current.edited_at = 'never mind', dt.datetime.now(dt.timezone.utc)
            rows[earlier.id] = current
            assert not await agent.unedited([earlier])
            assert not agent.recent[1]
            return {'Authorization': 'Bearer synthetic-review'}

        fri.chat.headers = headers
        try:
            await fri.talk(123, 1, 30, later.content, 'public', event=later)
            assert len(requests) == 1 and MARKER not in json.dumps(requests)
        finally:
            await fri.close()
    asyncio.run(scenario())


def test_all_changed_burst_rows_leave_while_fri_echo_and_unchanged_rows_stay():
    async def scenario():
        fri = SimpleNamespace(get_channel=lambda _: None, guild_id=123, api=AsyncMock(return_value={'ok': True}))
        agent = Agent(fri)
        channel = SimpleNamespace(id=456)
        events = [SimpleNamespace(id=mid, channel=channel, guild=None, content='original',
                  author=SimpleNamespace(id=11)) for mid in (100, 101, 102)]
        for event in events:
            cache(agent, channel, event)
        agent.recent[456].append({'id': '103', 'user_id': '99', 'fri': True,
            'provenance': [{'user_id': '11', 'revision': 0}], 'at': time.time(),
            'gene_error': False, 'text': 'hello'})
        current = {event.id: SimpleNamespace(content='original' if event.id == 102 else 'edited',
                   edited_at=None) for event in events}
        channel.fetch_message = AsyncMock(side_effect=lambda mid: current[mid])
        assert not await agent.unedited(events)
        assert [row['id'] for row in agent.recent[456]] == ['102', '103']
        agent.profile = AsyncMock(return_value={'enabled': True, 'revision': 0})
        # Channel absent from Discord's cache; Fri echo has no own revision.
        records = await agent.context_messages(456)
        assert await agent.unwithdrawn(456, records)
        fri.api.return_value = {'ok': False}
        assert not await agent.unwithdrawn(456, records)
    asyncio.run(scenario())


def test_a_reply_to_a_message_withdrawn_during_signin_is_refused_before_the_request(monkeypatch, tmp_path):
    async def scenario():
        fri, agent, _, _, channel, message, _, rows = environment(monkeypatch, tmp_path, channel_id=1)
        fri.data = tmp_path
        earlier = message('here is '+MARKER, user=20)
        cache(agent, channel, earlier)
        later = message('fri explain this?', user=30)
        later.reference = SimpleNamespace(message_id=earlier.id, channel_id=1)
        requests = []
        model(fri, requests)
        fri.chat_once = type(fri).chat_once.__get__(fri)
        async def headers():
            edited = copy.copy(earlier)
            edited.content, edited.edited_at = 'never mind', dt.datetime.now(dt.timezone.utc)
            rows[earlier.id] = edited
            assert not await agent.unedited([earlier])
            assert not agent.recent[1]
            return {'Authorization': 'Bearer synthetic-review'}
        fri.chat.headers = headers
        try:
            with pytest.raises(UserFeedbackCheckFailure, match='edited or deleted|conversation changed'):  # Either last check.
                await fri.talk(123, 1, 30, later.content, 'public', event=later)
            assert not requests  # Refused before the model sees the old words.
        finally:
            await fri.close()
    asyncio.run(scenario())


def test_a_transient_discord_error_does_not_withdraw_an_unchanged_message(monkeypatch, tmp_path):
    async def scenario():
        fri, agent, _, _, channel, message, _, rows = environment(monkeypatch, tmp_path, channel_id=1)
        fri.data = tmp_path
        earlier = message('fri what is the weather?')
        cache(agent, channel, earlier)
        original_fetch = channel.fetch_message.side_effect
        channel.fetch_message.side_effect = discord.HTTPException(
            SimpleNamespace(status=503, reason='Service Unavailable'), 'temporary failure')
        try:
            assert not await agent.unedited([earlier])
            assert str(earlier.id) not in agent.withdrawn  # Unconfirmed: unanswered, but not withdrawn.
            channel.fetch_message.side_effect = original_fetch
            assert await agent.still_addressed(earlier, answering=True)
            later = message('fri explain this?', user=30)
            later.reference = SimpleNamespace(message_id=earlier.id, channel_id=1)
            requests = []
            model(fri, requests)
            fri.chat_once = type(fri).chat_once.__get__(fri)
            await fri.talk(123, 1, 30, later.content, 'public', event=later)
            assert len(requests) == 1
        finally:
            await fri.close()

    asyncio.run(scenario())


@pytest.mark.parametrize('burst_input', [False, True])
@pytest.mark.parametrize('change', ['edited', 'deleted'])
def test_a_turn_whose_own_message_is_withdrawn_during_signin_is_refused(monkeypatch, tmp_path, burst_input, change):
    async def scenario():
        fri, agent, _, _, channel, message, _, rows = environment(monkeypatch, tmp_path, channel_id=1)
        fri.data = tmp_path
        secret = message('fri help with ' + MARKER)
        latest = message('fri please explain it') if burst_input else secret
        events = [secret, latest] if burst_input else [secret]
        burst = [(time.monotonic(), e, e.content) for e in events] if burst_input else []
        for event in events:
            cache(agent, channel, event)
        other = message('<@99> explain this?', user=30)
        other.reference = SimpleNamespace(message_id=secret.id, channel_id=1)
        quoted = await Invitation.create(agent, other)
        await quoted.admit()
        await quoted.collect(include_recent=False)
        assert secret.id in quoted.events
        requests = []
        model(fri, requests)
        fri.chat_once = type(fri).chat_once.__get__(fri)

        async def headers():
            if change == 'edited':
                current = copy.copy(secret)
                current.content, current.edited_at = 'never mind', dt.datetime.now(dt.timezone.utc)
                rows[secret.id] = current
            else:
                fetch = channel.fetch_message.side_effect
                def deleted(mid):
                    if mid == secret.id:
                        raise discord.NotFound(SimpleNamespace(status=404, reason='Not Found'), 'gone')
                    return fetch(mid)
                channel.fetch_message.side_effect = deleted
            # Another member's already-running mention notices the edit.
            assert not await quoted.current()
            assert quoted.refusal == 'nearby message changed'
            assert str(secret.id) in agent.withdrawn
            return {'Authorization': 'Bearer synthetic-review'}

        fri.chat.headers = headers
        try:
            with pytest.raises(UserFeedbackCheckFailure, match='edited or deleted|conversation changed'):  # Either last check.
                await fri.talk(123, 1, 20, latest.content, 'public', event=latest, burst=burst)
            assert not requests
        finally:
            await fri.close()

    asyncio.run(scenario())

