"""Core secondary-gate checks: web research respects erasure and DM image replies respect the DM switch."""

import asyncio
import datetime as dt
from unittest.mock import AsyncMock, Mock

import discord
import httpx
import pytest

from compat_tests.mention_helpers import environment
from compat_tests.panel_helpers import model
from compat_tests.test_fri_continuations import saved
from compat_tests.test_fri_fence_boundaries import place_of
from compat_tests.test_fri_image_share import QUERY, setup
from compat_tests.test_fri_timing import no_debounce
from fri.fri_actions import Actions
from fri.fri_chat import ChatResult

QUESTION = 'what is the current Python release?'


def researching(fri, agent, store, erasure):
    requests = []

    def handle(request):
        requests.append(request)
        return httpx.Response(200, text='')

    async def headers():
        if erasure == 'local, during the sign-in':
            agent.forget(20, erased=True)
        return {'authorization': 'Bearer research'}

    fri.chat.headers, fri.chat.transport = headers, httpx.MockTransport(handle)
    return requests


@pytest.mark.parametrize('erasure', ['gene, during the tool reads', 'local, during the sign-in', 'someone else'])
def test_web_research_is_never_asked_after_the_turns_fence_moved(monkeypatch, tmp_path, erasure):
    async def scenario():
        fri, agent, store, _, channel, message, calls, rows = environment(monkeypatch, tmp_path, channel_id=1)
        no_debounce(monkeypatch)
        channel, message, prefix = place_of(fri, agent, rows, channel, message, 'server')
        trigger = message(prefix+QUESTION)
        chosen = []

        async def respond(text, context, ready):
            await ready()
            if not chosen:
                chosen.append(sorted(context.get('actions', {})))
                return ChatResult(status='completed', action={'kind': 'web_search', 'query': QUESTION})
            return ChatResult(status='completed', reply='python 3 something')

        model(fri, tmp_path, respond)
        requests = researching(fri, agent, store, erasure)
        channels, moved = Actions.channels, []

        async def reading(self, *args, **kwargs):
            result = await channels(self, *args, **kwargs)
            if chosen and not moved:
                moved.append(True)
                if erasure.startswith('gene'):
                    store.personal_control('20', 'disable')
                elif erasure == 'someone else':
                    agent.forget(30, erased=True)
                    store.personal_control('30', 'disable')
            return result

        monkeypatch.setattr(Actions, 'channels', reading)
        try:
            await agent.handle(trigger)
            assert chosen and 'web_search' in chosen[0] and moved
            if erasure == 'someone else':
                assert len(requests) == 1 and QUESTION in requests[0].content.decode()
                return
            assert requests == []
            assert not saved(calls)
            trigger.reply.assert_not_awaited()
        finally:
            await fri.close()
    asyncio.run(scenario())


def dm_share(monkeypatch, tmp_path):
    fri, agent, event, _ = setup(monkeypatch, tmp_path)
    event.guild = None
    event.channel = Mock(spec=discord.DMChannel, id=999, fetch_message=AsyncMock(return_value=event))
    a = Actions(agent, 10, 999, False)
    a.event, a.message, a.media_allowed = event, QUERY, True
    a.scope = {'guild_id': '123', 'user_id': '10', 'channel_id': '456', 'conversation_id': 'private:999'}
    a.image_share.source_text, a.image_share.source_edited = QUERY, None
    agent.config['support_dms'] = True
    return fri, agent, event, a


def test_a_dm_image_replys_last_check_reads_its_switches_after_its_waits(monkeypatch, tmp_path):
    async def scenario():
        fri, agent, event, a = dm_share(monkeypatch, tmp_path)
        api = fri.api

        async def context(method, path, body=None):
            if path == '/chat/context':
                agent.config['support_dms'] = False
            return await api(method, path, body)

        fri.api = context
        try:
            assert await a.image_share.current() is False
        finally:
            await fri.close()
    asyncio.run(scenario())


def test_a_dm_image_replys_last_check_passes_with_everything_on(monkeypatch, tmp_path):
    async def scenario():
        fri, agent, event, a = dm_share(monkeypatch, tmp_path)
        try:
            assert await a.image_share.current() is True
        finally:
            await fri.close()
    asyncio.run(scenario())


def test_web_research_still_runs_with_nothing_changed(monkeypatch, tmp_path):
    async def scenario():
        fri, agent, store, _, channel, message, calls, rows = environment(monkeypatch, tmp_path, channel_id=1)
        no_debounce(monkeypatch)
        trigger = message('fri '+QUESTION)
        chosen = []

        async def respond(text, context, ready):
            await ready()
            if not chosen:
                chosen.append(True)
                return ChatResult(status='completed', action={'kind': 'web_search', 'query': QUESTION})
            return ChatResult(status='completed', reply='python 3 something')

        model(fri, tmp_path, respond)
        requests = researching(fri, agent, store, 'none')
        try:
            await agent.handle(trigger)
            assert len(requests) == 1 and requests[0].headers['authorization'] == 'Bearer research'
            assert dt.datetime
        finally:
            await fri.close()
    asyncio.run(scenario())
