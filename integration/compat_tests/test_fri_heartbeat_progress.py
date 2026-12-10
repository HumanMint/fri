"""A long heartbeat stage that keeps finishing work isn't stuck; one that stops is, and a model call can't hide it."""

import asyncio
import json
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

from compat_tests.test_fri_chat import response_event
from compat_tests.test_fri_heartbeat import heartbeat as heartbeat  # noqa: F401
from compat_tests.test_fri_learning import learning as learning  # noqa: F401
from fri.fri_agent_model import ATTENTION, analyze
from fri.fri_chat import Chat
from fri.fri_watch import STALL, Watch


def clocks(monkeypatch):
    """One fake monotonic clock for the tick's progress marks and the watch that reads them."""
    clock = [1000.0]
    fake = SimpleNamespace(time=time.time, monotonic=lambda: clock[0])
    monkeypatch.setattr('fri.fri_agent.time', fake)
    monkeypatch.setattr('fri.fri_watch.time', fake)
    return clock


def watched(agent):
    """What the owner's watch makes of the heartbeat now: 'ok' or 'stalled'."""
    return Watch(SimpleNamespace(agent=agent)).stalled()[0]


def answering(content):
    return lambda request: httpx.Response(200, text='data: '+json.dumps(response_event(content=content))+'\n\n')


QUIET = json.dumps({'action': 'quiet', 'source_id': '', 'reason': ''})


def test_a_model_call_that_only_keeps_its_stream_alive_ends_at_its_deadline(monkeypatch):
    monkeypatch.setattr('fri.fri_agent_model.DEADLINE', 0.3, raising=False)

    class KeepAlive(httpx.AsyncByteStream):  # SSE comments only: never an event, never an idle read timeout.
        async def __aiter__(self):
            while True:
                yield b': keepalive\n\n'
                await asyncio.sleep(0.02)

    def handler(request):
        return httpx.Response(200, headers={'content-type': 'text/event-stream'}, stream=KeepAlive())
    chat = Chat(SimpleNamespace(access_token=lambda: 'plan-auth'), httpx.MockTransport(handler))

    async def scenario():
        return await asyncio.wait_for(analyze(chat, 'Decide.', {}, 'gpt-6-luna', 'low', ATTENTION), 5)
    assert asyncio.run(scenario()) == ({}, {}, 'interrupted')


@pytest.mark.parametrize('where', ['a stage', 'a model call'])
def test_a_tick_that_stops_moving_is_still_stuck(heartbeat, monkeypatch, where):  # noqa: F811
    clock, agent = clocks(monkeypatch), heartbeat.agent
    agent.record = AsyncMock()

    async def scenario():
        entered, release = asyncio.Event(), asyncio.Event()
        async def hung(*args):
            entered.set()
            await release.wait()
            return answering(QUIET)(None) if args else None
        if where == 'a stage':
            agent.check_memes = hung
        else:  # A request that never ends: its deadline is far off on this clock, so only the watch can tell.
            transport = httpx.MockTransport(hung)
            heartbeat.fri.chat = Chat(SimpleNamespace(access_token=lambda: 'plan-auth'), transport)
            agent.attend = lambda: agent.run('attention', 'Decide.', {}, ATTENTION)
        tick = asyncio.create_task(agent.heartbeat.coro(agent))
        await asyncio.wait_for(entered.wait(), 5)
        clock[0] += STALL
        assert watched(agent) == 'stalled'
        release.set()
        await asyncio.wait_for(tick, 5)
    asyncio.run(scenario())
