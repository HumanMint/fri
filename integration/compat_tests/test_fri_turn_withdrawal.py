"""fri #129: a member's message withdrawn after Fri saved their exchange stops coming back as history.

Against the real controller. One that offers turn-withdrawal drops the exchange; an older one runs Fri as before.
"""
import asyncio
import copy
import datetime as dt
import json
import logging
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import discord
import pytest

from compat_tests.test_fri_mentions import environment
from compat_tests.test_fri_unsend import no_debounce
from compat_tests.test_fri_withdrawn_rows import model as real_model
from fri.fri_turn_withdrawal import CAPABILITY
from fri.persona.assemble import FOLLOWUP_VOICE

MARKER = 'synthetic-private-marker'
WITHDRAW = '/chat/turn/withdraw'


async def world(monkeypatch, tmp_path, capable=True):
    fri, agent, store, _, channel, message, calls, rows = environment(monkeypatch, tmp_path, channel_id=1)
    no_debounce(monkeypatch)
    fri.data = tmp_path
    offered = frozenset((await fri.api('GET', '/fri/contract'))['capabilities'])
    assert CAPABILITY in offered
    fri.capabilities = offered if capable else offered-{CAPABILITY}
    requests = []
    real_model(fri, requests)
    fri.chat_once = type(fri).chat_once.__get__(fri)

    def said(text, user=20):
        event = message(text, user=user)
        event.reply.return_value = SimpleNamespace(id=event.id+100, content='okay', edit=AsyncMock())
        return event
    return SimpleNamespace(fri=fri, agent=agent, store=store, channel=channel, said=said, calls=calls, rows=rows,
                           requests=requests)


def saved(w, user='20'):
    return str(w.store.chat_context('123', 'public:1', user)['turns'])


async def settled(w):
    await asyncio.gather(*w.agent.saved_turns.tasks)


async def edited_while_another_turn_carries_it(w, earlier):
    """The probe: a reply to the message, which its author edits while Fri answers that reply."""
    intermediate = w.said('fri explain that caption?', user=30)
    intermediate.reference = SimpleNamespace(message_id=earlier.id, channel_id=1)
    original = w.fri.chat.transport.handler
    async def editing_during_response(request):
        response = original(request)
        current = copy.copy(earlier)
        current.content, current.edited_at = 'current safe caption', discord.utils.utcnow()
        w.rows[earlier.id] = current
        await w.fri.on_raw_message_edit(SimpleNamespace(channel_id=1, message=current))
        return response
    w.fri.chat.transport.handler = editing_during_response
    await w.agent.handle(intermediate)
    w.fri.chat.transport.handler = original
    assert str(earlier.id) in w.agent.withdrawn or earlier.id in w.agent.revised


async def later_unrelated_request(w):
    await settled(w)
    w.requests.clear()
    await w.agent.handle(w.said('fri hi'))
    assert w.requests
    return str(w.requests)


@pytest.mark.parametrize('mode', ['send', 'withdraw', 'continuation', 'legacy', 'fallback'])
def test_followup_on_captured_reply_and_last_send_guard(monkeypatch, tmp_path, mode):
    import anthropic
    import httpx2

    from fri.state.fri_followup_store import control
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2] / 'tests'))
    from test_claude_fallback import REPLY, claude_sse
    async def scenario():
        w = await world(monkeypatch, tmp_path)
        w.fri.followups_enabled = True
        monkeypatch.setattr('fri.fri_memory.server_wide', lambda *_: True)
        monkeypatch.setattr('fri.fri.server_wide', lambda *_: True)
        original = w.said('i have an exam')
        original.created_at = discord.utils.snowflake_time(original.id)
        event = dt.datetime.now(dt.timezone.utc) + dt.timedelta(days=1)
        source = {'kind': 'discord_message', 'id': str(original.id), 'user_id': '20', 'channel_id': '1', 'guild_id': '123', 'display_name': 'member 20'}
        with w.store.connection() as db:
            control(db, '20', 'on')
            db.execute('UPDATE followup_consent SET started=?', (time.time()-5,))
        w.store.save_chat('123', 'public:1', '20', 0, f'i have an exam at {event:%Y-%m-%d %H:%M} UTC', 'okay', 'model', 'high', source=source, provenance=[], audience='server', followup_source_version=str(original.created_at))
        with w.store.connection() as db:
            event_at = time.time()-1
            db.execute('UPDATE followup_pending SET event_at=?', (event_at,))
            db.execute('UPDATE followup_spent SET event_at=?', (event_at,))
        greeting = w.said('fri hi')
        claude_requests = []
        def provider(request):
            claude_requests.append(json.loads(request.content))
            return httpx2.Response(429, json={'type': 'error', 'error': {'type': 'rate_limit_error', 'message': 'synthetic'}}) if mode == 'fallback' else httpx2.Response(200, headers={'content-type': 'text/event-stream'}, text=claude_sse(json.dumps(REPLY), 'message_stop'))
        client = anthropic.DefaultAsyncHttpxClient
        monkeypatch.setattr(anthropic, 'DefaultAsyncHttpxClient', lambda **kw: client(transport=httpx2.MockTransport(provider), **kw))
        if mode != 'legacy':
            w.fri.chat.reply_budget = SimpleNamespace(reserve=AsyncMock(side_effect=lambda *_: SimpleNamespace(used_before_micros=0, authorize_send=Mock(), release_proven_unsent=AsyncMock())), settle_verified=AsyncMock())
            w.fri.chat.reply_keys = {'claude': 'synthetic', 'openai': 'synthetic'}
        if mode == 'continuation':
            current = w.agent.followup_current
            async def interrupted(*args):
                stood = await current(*args)
                w.agent.commit = lambda _: False
                return stood
            w.agent.followup_current = interrupted
        if mode == 'withdraw':
            calls = 0
            async def fetch(mid):
                nonlocal calls
                if mid != original.id:
                    return w.rows[mid]
                calls += 1
                if calls == 2:
                    w.agent.withdraw(original)
                return original
            w.channel.fetch_message.side_effect = fetch
        try:
            await w.agent.handle(greeting)
            if mode == 'continuation':
                assert not claude_requests and not w.requests and not greeting.reply.await_count
                return
            if mode == 'legacy':
                assert FOLLOWUP_VOICE not in w.requests[-1]['instructions'] and 'follow_up' not in json.dumps(w.requests[-1])
                assert not any(path.endswith('/followups/claim') for path, _ in w.calls)
                return
            assert FOLLOWUP_VOICE in claude_requests[0]['system'][0]['text'] and 'follow_up' in json.dumps(claude_requests[0])
            if mode == 'fallback':
                assert 'follow_up' not in json.dumps(w.requests[-1]) and greeting.reply.await_count == 1
                return
            if mode == 'withdraw':
                assert not greeting.reply.await_count and 'fri hi' not in saved(w)
            else:
                assert greeting.reply.await_count == 1
                with w.store.connection() as db:
                    saved_turn = db.execute('SELECT input,reply,verbatim FROM chat_turns ORDER BY id DESC').fetchone()
                    assert saved_turn['input'] == 'fri hi' and saved_turn['reply'] == '[follow-up reply omitted]' and not saved_turn['verbatim'] and not w.agent.drawn and not db.execute('SELECT 1 FROM personal_notes').fetchone()
        finally:
            await w.fri.close()
    asyncio.run(scenario())


def test_a_withdrawn_messages_saved_turn_stays_out_of_a_later_unrelated_request(monkeypatch, tmp_path):
    async def scenario():
        w = await world(monkeypatch, tmp_path)
        try:
            earlier = w.said('fri explain '+MARKER)
            await w.agent.handle(earlier)
            assert MARKER in saved(w)
            await edited_while_another_turn_carries_it(w, earlier)
            assert MARKER not in await later_unrelated_request(w)
            assert MARKER not in saved(w)
            assert [p for p, _ in w.calls].count(WITHDRAW) == 1  # Once, though both an edit and a revise saw it.
        finally:
            await w.fri.close()
    asyncio.run(scenario())


def test_a_deleted_messages_saved_turn_goes_too(monkeypatch, tmp_path):
    async def scenario():
        w = await world(monkeypatch, tmp_path)
        try:
            earlier = w.said('fri explain '+MARKER)
            await w.agent.handle(earlier)
            await w.agent.handle(w.said('fri and lunch?'))
            del w.rows[earlier.id]
            await w.fri.on_raw_message_delete(SimpleNamespace(channel_id=1, message_id=earlier.id))
            assert MARKER not in await later_unrelated_request(w)
            assert 'fri and lunch?' in saved(w)  # Only the exchange holding it.
            await w.fri.on_raw_message_delete(SimpleNamespace(channel_id=1, message_id=earlier.id+5000))
            await w.fri.on_raw_bulk_message_delete(SimpleNamespace(channel_id=1, message_ids={earlier.id}))
            await settled(w)
            assert [p for p, _ in w.calls].count(WITHDRAW) == 1  # Never for a message it saved nothing for.
        finally:
            await w.fri.close()
    asyncio.run(scenario())


def test_withdrawn_while_its_save_was_on_the_way(monkeypatch, tmp_path):
    async def scenario():
        w = await world(monkeypatch, tmp_path)
        api = w.fri.api
        earlier = w.said('fri explain '+MARKER)
        async def saving(method, path, payload=None):
            result = await api(method, path, payload)
            if path == '/chat/turn':  # Landed; the edit comes in before Fri hears back.
                w.agent.withdraw(earlier)
            return result
        w.fri.api = saving
        try:
            await w.agent.handle(earlier)
            w.fri.api = api
            assert MARKER not in await later_unrelated_request(w)
            assert MARKER not in saved(w)
        finally:
            await w.fri.close()
    asyncio.run(scenario())


def test_withdrawn_after_a_save_whose_reply_was_lost(monkeypatch, tmp_path):
    """Sol r1 of fri #143: the save landed, but Fri lost the reply (the API reports the controller unreachable)."""
    async def scenario():
        from fri.fri_errors import ControllerUnavailable
        w = await world(monkeypatch, tmp_path)
        api = w.fri.api
        earlier = w.said('fri explain '+MARKER)
        async def saving(method, path, payload=None):
            result = await api(method, path, payload)
            if path == '/chat/turn':  # Landed, then the connection dropped before the reply.
                raise ControllerUnavailable('controller unreachable')
            return result
        w.fri.api = saving
        try:
            await w.agent.handle(earlier)
            w.fri.api = api
            w.agent.withdraw(earlier)
            await asyncio.sleep(0)
            for _ in range(5):  # The withdrawal call runs in the background.
                await asyncio.sleep(0.01)
            assert MARKER not in await later_unrelated_request(w)
            assert MARKER not in saved(w)
        finally:
            await w.fri.close()
    asyncio.run(scenario())


def test_an_older_controller_runs_as_before(monkeypatch, tmp_path):
    async def scenario():
        w = await world(monkeypatch, tmp_path, capable=False)
        try:
            earlier = w.said('fri explain '+MARKER)
            await w.agent.handle(earlier)
            await edited_while_another_turn_carries_it(w, earlier)
            await w.fri.on_raw_message_delete(SimpleNamespace(channel_id=1, message_id=earlier.id))
            await later_unrelated_request(w)
            assert WITHDRAW not in [p for p, _ in w.calls] and not w.agent.saved_turns.saved
            assert MARKER in saved(w)  # What an older controller keeps, as before.
        finally:
            await w.fri.close()
    asyncio.run(scenario())


def test_a_failed_withdrawal_is_logged_without_words_and_the_turn_goes_on(monkeypatch, tmp_path, caplog):
    caplog.set_level(logging.DEBUG)
    async def scenario():
        w = await world(monkeypatch, tmp_path)
        api = w.fri.api
        async def failing(method, path, payload=None):
            if path == WITHDRAW:
                raise TimeoutError()
            return await api(method, path, payload)
        w.fri.api = failing
        try:
            earlier = w.said('fri explain '+MARKER)
            await w.agent.handle(earlier)
            await w.fri.on_raw_message_delete(SimpleNamespace(channel_id=1, message_id=earlier.id))
            later = w.said('fri hi')
            await settled(w)
            await w.agent.handle(later)
            later.reply.assert_awaited()
            assert any('not dropped' in line and 'TimeoutError' in line for line in caplog.messages)
            assert MARKER not in caplog.text
        finally:
            await w.fri.close()
    asyncio.run(scenario())


@pytest.mark.parametrize('capable', [True, False])
def test_the_panel_and_mentions_ask_nothing(capable):
    from fri.fri_turn_withdrawal import SavedTurns
    agent = SimpleNamespace(fri=SimpleNamespace(capabilities=frozenset({CAPABILITY} if capable else ())),
                            withdrawn={}, revised={}, unsent={})
    turns = SavedTurns(agent)
    scope = {'guild_id': '123', 'channel_id': '1', 'conversation_id': 'public:1', 'user_id': '20'}
    turns.kept({**scope, 'source': {'kind': 'discord_interaction', 'id': '5'}}, {'ok': True}, (0, 0))
    turns.kept({**scope, 'source': {'kind': 'discord_message', 'id': '6'}, 'mention_grant': 'a'*64}, {'ok': True}, (0, 0))
    turns.kept({**scope, 'source': {'kind': 'discord_message', 'id': '7'}}, {'ok': True, 'kept': False}, (0, 0))
    assert not turns.saved


@pytest.mark.parametrize('how', ['edit', 'delete'])
def test_the_issues_scenario_a_message_taken_back_after_its_turn_was_saved(monkeypatch, tmp_path, how):
    """fri #129 as reported: the member's message was answered and its exchange saved, nothing was handling or
    carrying it any more, and then its author edited or deleted it. A later unrelated turn's request, and the
    controller's copy of their exchanges, no longer hold the old words."""
    async def scenario():
        w = await world(monkeypatch, tmp_path)
        try:
            earlier = w.said('fri explain '+MARKER)
            await w.agent.handle(earlier)
            await settled(w)
            assert MARKER in saved(w) and not w.agent.handling[earlier.id]
            if how == 'edit':
                current = copy.copy(earlier)
                current.content, current.edited_at = 'fri explain the safe caption', discord.utils.utcnow()
                w.rows[earlier.id] = current
                await w.fri.on_raw_message_edit(SimpleNamespace(channel_id=1, message=current))
            else:
                del w.rows[earlier.id]
                await w.fri.on_raw_message_delete(SimpleNamespace(channel_id=1, message_id=earlier.id))
            assert MARKER not in await later_unrelated_request(w)
            assert MARKER not in saved(w)
            assert [p for p, _ in w.calls].count(WITHDRAW) == 1
        finally:
            await w.fri.close()
    asyncio.run(scenario())
