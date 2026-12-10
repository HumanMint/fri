"""A turn's privacy fence at each boundary after an awaited read: its model requests and tool steps, and its last check
before sending, a rerun's memory listing included (fri #264, #265, #266)."""

import asyncio
import datetime as dt
import json
from types import MethodType, SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

from compat_tests.fence_helpers import ERASURES, direct, erasing
from compat_tests.mention_helpers import environment
from compat_tests.panel_helpers import MARKER, model
from compat_tests.test_fri_chat import response_event
from compat_tests.test_fri_continuations import saved
from compat_tests.test_fri_timing import no_debounce
from fri.fri import Fri
from fri.fri_chat import Chat, ChatResult
from fri.fri_history_search import FIELDS
from fri.fri_image_share import send_reply


def place_of(fri, agent, rows, channel, message, place):
    """environment()'s member 20 in its channel, or in a DM with Fri: the channel, a message maker, its prefix."""
    if place == 'dm':
        return (*direct(fri, agent, rows), '')
    return channel, message, 'fri '


@pytest.mark.parametrize('place', ['server', 'dm'])
def test_a_forget_me_landing_before_a_model_request_keeps_the_question_from_it(monkeypatch, tmp_path, place):
    """fri #265: their "forget me" comes in while a turn's last checks before its model request wait on Gene. Fri
    counts it at once, before Gene has it, so Gene's turn check passes and the question went to the model anyway
    (only the reply was held back after). The turn's fence carries that count beside the revision, checked after the
    request's last wait: nothing reaches the model, nothing goes out or is saved. On the rerun of an edited question
    (fri #248), and on a first handling."""
    async def scenario():
        fri, agent, store, _, channel, message, calls, rows = environment(monkeypatch, tmp_path, channel_id=1)
        no_debounce(monkeypatch)
        channel, message, prefix = place_of(fri, agent, rows, channel, message, place)
        trigger = message(prefix+'whats teh best ' + MARKER)
        requests, copies = [], []
        async def respond(text, context, ready):
            await ready()
            requests.append(text)
            return ChatResult(status='completed', reply='an answer')
        model(fri, tmp_path, respond)
        api, forgot = fri.api, []
        async def checked(method, path, payload=None):
            result = await api(method, path, payload)
            # The request's own check with Gene: the first one the turn makes (the rerun's, on a rerun).
            if path == '/chat/turn/check' and not forgot:
                forgot.append(True)
                agent.forget(20, erased=True)  # As receive() takes in their "forget me", before Gene has it.
            return result
        fri.api = checked
        try:
            await agent.handle(trigger)
            assert forgot
            assert requests == []
            trigger.reply.assert_not_awaited()
            assert not any(made.reply.await_count for made in copies)
            assert not saved(calls) and agent.ledger.snapshot()['in_flight'] == 0
        finally:
            await fri.close()
    asyncio.run(scenario())


@pytest.mark.parametrize('place', ['server', 'dm'])
def test_a_forget_me_landing_during_a_tool_steps_reads_stops_the_tool(monkeypatch, tmp_path, place):
    """fri #265 at a tool step: their "forget me" comes in while the step's own checks read Discord, after the model
    chose it. The step checks the turn's fence after those reads, before it acts: the tool never runs, and nothing
    goes out or is saved."""
    async def scenario():
        fri, agent, store, _, channel, message, calls, rows = environment(monkeypatch, tmp_path, channel_id=1)
        no_debounce(monkeypatch)
        channel, message, prefix = place_of(fri, agent, rows, channel, message, place)
        question = 'what is the current Python release?'
        trigger = message(prefix+question)
        found = {'kind': 'web_search', 'query': question, 'answer': 'public evidence',
                 'sources': ['https://www.python.org/downloads/'], 'checked_at': dt.datetime.now(dt.timezone.utc).isoformat()}
        lookup = AsyncMock(return_value=(found, {}, 'completed'))
        monkeypatch.setattr('fri.fri_actions.lookup', lookup)
        requests = []
        async def respond(text, context, ready):
            await ready()
            requests.append(sorted(context.get('actions', {})))
            if len(requests) == 1:
                return ChatResult(status='completed', action={'kind': 'web_search', 'query': question})
            return ChatResult(status='completed', reply='public evidence')
        model(fri, tmp_path, respond)
        from fri.fri_actions import Actions
        channels, forgot = Actions.channels, []
        async def reading(self, *args, **kwargs):
            result = await channels(self, *args, **kwargs)
            if requests and not forgot:  # The step's own access read, once the model chose it.
                forgot.append(True)
                agent.forget(20, erased=True)
            return result
        monkeypatch.setattr(Actions, 'channels', reading)
        try:
            await agent.handle(trigger)
            assert 'web_search' in requests[0] and forgot
            lookup.assert_not_awaited()
            assert len(requests) == 1
            trigger.reply.assert_not_awaited()
            assert not saved(calls) and agent.ledger.snapshot()['in_flight'] == 0
        finally:
            await fri.close()
    asyncio.run(scenario())


@pytest.mark.parametrize('erasure', ERASURES)
def test_a_dm_reply_is_held_to_its_baseline_through_its_last_membership_lookup(monkeypatch, tmp_path, erasure):
    """fri #266: a DM reply passed Gene's last check, then they erased through Gene while Fri looked up, one last
    time, that they're still in the server. The reply went out, and its save was refused. After that lookup Fri
    checks their privacy with Gene again: nothing goes out or is saved. Their "forget me" here was caught already, and
    another member's erasure changes nothing."""
    async def scenario():
        fri, agent, store, _, _, _, calls, rows = environment(monkeypatch, tmp_path, channel_id=1)
        no_debounce(monkeypatch)
        channel, message = direct(fri, agent, rows)
        trigger = message('whats the best album')
        composed = []
        async def respond(text, context, ready):
            await ready()
            composed.append(True)
            return ChatResult(status='completed', reply='an answer')
        model(fri, tmp_path, respond)
        erase = erasing(agent, store, erasure)
        async def member(user, **kwargs):
            if composed and composed.pop():  # The lookup after the model: the reply's last before it goes out.
                erase()
            return SimpleNamespace(id=20)
        agent.member = AsyncMock(side_effect=member)
        try:
            await agent.handle(trigger)
            assert not composed  # That lookup ran.
            outcomes = agent.ledger.snapshot()
            assert outcomes['in_flight'] == 0
            if erasure == 'someone else':
                trigger.reply.assert_awaited_once()
                assert len(saved(calls)) == 1
                return
            trigger.reply.assert_not_awaited()
            assert not saved(calls) and outcomes['withheld'].get('author privacy changed') == 1  # Composed.
        finally:
            await fri.close()
    asyncio.run(scenario())


def test_a_dm_reply_stops_if_dms_go_off_during_its_last_privacy_read(monkeypatch, tmp_path):
    """fri #272 review: Gene's revision read after a DM reply's last membership lookup is a wait of its own. DMs going
    off during it stop the reply, as they do during the lookup (Agent.dm_closed): nothing goes out or is saved."""
    async def scenario():
        fri, agent, store, _, _, _, calls, rows = environment(monkeypatch, tmp_path, channel_id=1)
        no_debounce(monkeypatch)
        channel, message = direct(fri, agent, rows)
        trigger = message('whats the best album')
        composed, looked = [], []
        async def respond(text, context, ready):
            await ready()
            composed.append(True)
            return ChatResult(status='completed', reply='an answer')
        model(fri, tmp_path, respond)
        async def member(user, **kwargs):
            if composed and composed.pop():  # The lookup after the model: the reply's last before it goes out.
                looked.append(True)
            return SimpleNamespace(id=20)
        agent.member = AsyncMock(side_effect=member)
        revision = agent.revision
        async def reading(user):
            current = await revision(user)
            if looked:  # The read after that lookup: DMs go off while it waits.
                agent.config['support_dms'] = False
            return current
        agent.revision = reading
        try:
            await agent.handle(trigger)
            assert looked and not agent.config['support_dms']
            trigger.reply.assert_not_awaited()
            assert not saved(calls) and agent.ledger.snapshot()['in_flight'] == 0
        finally:
            await fri.close()
    asyncio.run(scenario())


@pytest.mark.parametrize('race', ['clear', 'provider', 'send'])
def test_dm_history_real_reply_fences_and_retention(monkeypatch, tmp_path, race):
    monkeypatch.setenv('FRI_DATA', str(tmp_path))
    async def scenario():
        fri, agent, store, _, _, _, calls, rows = environment(monkeypatch, tmp_path, channel_id=1)
        no_debounce(monkeypatch)
        monkeypatch.setenv('FRI_DM_HISTORY_SEARCH', '1')
        channel, message = direct(fri, agent, rows)
        channel.me, channel.recipient.bot = fri.user, False
        source, trigger = message('archive canary played'), message('search our dm for played')
        source.created_at = trigger.created_at = dt.datetime.now(dt.timezone.utc)
        async def history(**kwargs):
            yield source
        channel.history = history
        requests = []
        def respond(request):
            requests.append(json.loads(request.content))
            action = {**dict.fromkeys(FIELDS, ''), 'kind': 'history_search', 'query': 'played'}
            body = {'reply': '', 'notes': [], 'request_draft': None, 'action': action} if len(requests) == 1 else {
                'reply': 'derived canary answer', 'notes': [], 'request_draft': None}
            return httpx.Response(200, text='data: '+json.dumps(response_event(content=json.dumps(body)))+'\n\n')
        fri.chat = Chat(SimpleNamespace(access_token=lambda: 'synthetic'), httpx.MockTransport(respond))
        async def headers():
            if race == 'provider' and requests:
                agent.unsend(channel.id, [source.id], fri.guild_id)
            return {'Authorization': 'Bearer synthetic'}
        fri.chat.headers = headers
        fri.chat_once = MethodType(Fri.chat_once, fri)
        async def sending(*args, **kwargs):
            if race == 'send':
                agent.unsend(channel.id, [source.id], fri.guild_id)
            return await send_reply(*args, **kwargs)
        monkeypatch.setattr('fri.fri_image_share.send_reply', sending)
        try:
            await agent.handle(trigger)
            assert len(requests) == (1 if race == 'provider' else 2)
            assert race == 'provider' or 'archive canary played' in json.dumps(requests[1])
            if race == 'clear':
                trigger.reply.assert_awaited_once()
                assert 'derived canary answer' in str(trigger.reply.await_args)
                assert saved(calls) and 'Earlier check' in str(store.chat_context('123', 'private:555', '20'))
                with store.connection() as db:
                    assert all(value not in '\n'.join(db.iterdump()) for value in ('archive canary played', 'derived canary answer', str(source.id)))
                assert all(value not in str(saved(calls)) for value in ('archive canary played', 'derived canary answer', str(source.id)))
                assert all(str(channel.id) not in str(v) for turn in saved(calls) for k, v in turn.items() if k not in ('source', 'conversation_id'))
            else:
                trigger.reply.assert_not_awaited()
                assert not saved(calls)
        finally:
            await fri.close()
    asyncio.run(scenario())
