"""A short line a member adds while Fri composes (round-2 MA2): the turn it joins answers both, once."""

import asyncio
import copy
import datetime as dt
from types import SimpleNamespace
from unittest.mock import AsyncMock

import discord
import pytest

from compat_tests.mention_helpers import environment
from compat_tests.test_fri_timing import no_debounce
from fri.fri_actions import Actions
from fri.fri_chat import ChatResult

QUESTION = 'fri whats a good starter mod'
DETAIL = 'for minecraft 1.21'
ANSWER = 'fabric api and sodium. obviously'


class Model:
    """Fri's real last checks before each request (where a turn commits), around a fake model. `waits` holds a
    request, by number from 1, 'before' its last checks or 'after' them (sent): `reached[n]` is set, then it
    waits for `hold[n]`. A result may be a function of the request's text and context."""

    def __init__(self, fri, tmp_path, *results, waits=None):
        fri.data = tmp_path
        fri.chat_once = type(fri).chat_once.__get__(fri)
        fri.chat = SimpleNamespace(respond=self.respond)
        self.results = list(results) or [{'reply': ANSWER}]
        self.waits, self.requests, self.calls = waits or {}, [], 0
        self.reached = {n: asyncio.Event() for n in self.waits}
        self.hold = {n: asyncio.Event() for n in self.waits}

    async def pause(self, n, when):
        if self.waits.get(n) == when:
            self.reached[n].set()
            await self.hold[n].wait()

    async def respond(self, text, context, *, ready=None):
        self.calls += 1
        n = self.calls
        await self.pause(n, 'before')
        await ready()
        self.requests.append((text, context))
        await self.pause(n, 'after')
        result = self.results.pop(0) if len(self.results) > 1 else self.results[0]
        return ChatResult(status='completed', **(result(text, context) if callable(result) else result))


def members(message):
    """environment()'s messages, whose replies Discord takes as posts of their own."""
    def made(*args, **kwargs):
        event = message(*args, **kwargs)
        event.reply.side_effect = lambda text, **_: SimpleNamespace(id=event.id+7, content=text, channel=event.channel, delete=AsyncMock())
        return event
    return made


async def until(condition, timeout=5):
    async with asyncio.timeout(timeout):
        while not condition():
            await asyncio.sleep(0.01)


def saved(calls):
    return [payload for path, payload in calls if path == '/chat/turn']


def burst_of(context):
    return [row['text'] for row in context.get('message_burst', [])]


def counted(agent):
    """The silence ledger's account of the messages addressed to Fri (see fri_ledger): their kinds, how many are still
    being handled, and how each was settled."""
    outcomes = agent.ledger.snapshot()
    return (outcomes['addressed'], outcomes['in_flight'],
            {key: outcomes[key] for key in ('answered', 'told_why', 'quiet', 'withheld')})


ANSWERED = ({'name': 1}, 0, {'answered': 1, 'told_why': {}, 'quiet': {}, 'withheld': {}})  # The question, once.


def deleted(channel, rows, event):
    """Discord has it deleted from now on: fetching it or replying to it is refused."""
    rows.pop(event.id)
    event.reply.side_effect = discord.NotFound(SimpleNamespace(status=404, reason='Not Found'), 'gone')
    fetch = channel.fetch_message.side_effect
    def gone(mid):
        if mid == event.id:
            raise discord.NotFound(SimpleNamespace(status=404, reason='Not Found'), 'gone')
        return fetch(mid)
    channel.fetch_message.side_effect = gone


def edited(rows, event, text='for minecraft 1.20'):
    current = copy.copy(event)
    current.content, current.edited_at = text, dt.datetime.now(dt.timezone.utc)
    rows[event.id] = current
    return current


async def finish(fri, tasks):
    await asyncio.gather(*tasks, return_exceptions=True)
    await fri.close()


# A clarification that opens like a song correction but names no song ("i meant to say ...") is just words.
@pytest.mark.parametrize('line', [DETAIL, 'i meant to say minecraft 1.21', 'i meant to ask about minecraft 1.21'])
def test_a_short_unaddressed_line_does_not_reopen_a_turn(monkeypatch, tmp_path, line):
    async def scenario():
        fri, agent, _, _, _, message, calls, _ = environment(monkeypatch, tmp_path, channel_id=1)
        message = members(message)
        no_debounce(monkeypatch)
        model = Model(fri, tmp_path, waits={1: 'before'})
        question = message(QUESTION)
        tasks = [asyncio.create_task(agent.handle(question))]
        try:
            await asyncio.wait_for(model.reached[1].wait(), 5)  # Composing, its request not built yet.
            detail = message(line)  # No "fri" in it.
            tasks.append(asyncio.create_task(agent.handle(detail)))
            await until(lambda: tasks[1].done() or detail.id in agent.replying)
            model.hold[1].set()
            await asyncio.wait_for(asyncio.gather(*tasks), 5)
            assert len(model.requests) == 1
            text, context = model.requests[0]
            assert text == QUESTION and burst_of(context) == []
            question.reply.assert_awaited_once()
            detail.reply.assert_not_awaited()
            [turn] = saved(calls)
            assert turn['source']['id'] == str(question.id)
            assert not turn['burst']
        finally:
            await finish(fri, tasks)
    asyncio.run(scenario())


@pytest.mark.parametrize('case', ['late', 'another member', 'long', 'ping', 'dm', 'someone spoke between',
                                  'reply to someone', 'gene control', 'usage report', 'song correction'])
def test_other_lines_while_fri_composes_go_as_before(monkeypatch, tmp_path, case):
    async def scenario():
        fri, agent, _, _, channel, message, calls, _ = environment(monkeypatch, tmp_path, channel_id=1)
        message = members(message)
        no_debounce(monkeypatch)
        model = Model(fri, tmp_path, waits={1: 'before'})
        reached, held = model.reached[1], model.hold[1]
        if case in ('gene control', 'usage report'):  # Their own paths, which take no line while in flight.
            api = fri.api
            async def checking(method, path, payload=None):
                if path in ('/controls/catalog', '/agent/usage'):
                    reached.set()
                    await held.wait()
                return await api(method, path, payload)
            fri.api = checking
        first = {'gene control': 'fri skip track', 'usage report': 'fri usage today'}.get(case, QUESTION)
        author = 10 if case == 'usage report' else 20  # The owner.
        question = message(first, user=author, age=6 if case == 'late' else 0)
        if case == 'dm':
            agent.config['support_dms'] = True
            question.guild = None
        tasks = [asyncio.create_task(agent.handle(question))]
        try:
            await asyncio.wait_for(reached.wait(), 5)
            if case == 'someone spoke between':
                tasks.append(asyncio.create_task(agent.handle(message('lol create mod', user=30))))
                await until(lambda: tasks[-1].done())
            text = {'long': 'for minecraft 1.21 ' + 'and also '*40, 'ping': '<@99> for minecraft 1.21',
                    'song correction': "wrong song, it's To The Moon"}.get(case, DETAIL)  # Its own path.
            detail = message(text, user=30 if case == 'another member' else author)
            if case == 'dm':
                detail.guild = None
            if case == 'reply to someone':
                other = message('anyone got a modpack', user=30, age=60)
                detail.reference = SimpleNamespace(message_id=other.id, channel_id=1, resolved=None)
            tasks.append(asyncio.create_task(agent.handle(detail)))
            await until(lambda: tasks[-1].done() or detail.id in agent.replying)
            held.set()
            await asyncio.wait_for(asyncio.gather(*tasks), 10)
            assert all(burst_of(context) == [] for _, context in model.requests)  # Never one turn for both.
            if case in ('ping', 'dm'):  # Spoken to Fri: its own turn after the first, as before.
                assert [text for text, _ in model.requests] == [QUESTION, DETAIL]
                assert question.reply.await_args.args[0] == detail.reply.await_args.args[0] == ANSWER
            else:
                detail.reply.assert_not_awaited()
                assert len(model.requests) == (case not in ('gene control', 'usage report'))
                assert not any(path == '/chat/turn' and payload['source']['id'] == str(detail.id)
                               for path, payload in calls)
        finally:
            held.set()
            await finish(fri, tasks)
    asyncio.run(scenario())

def test_a_line_from_before_an_erasure_does_not_join(monkeypatch, tmp_path):
    async def scenario():
        fri, agent, _, _, _, message, calls, _ = environment(monkeypatch, tmp_path, channel_id=1)
        message = members(message)
        no_debounce(monkeypatch)
        model = Model(fri, tmp_path, waits={1: 'before'})
        question = message(QUESTION)
        tasks = [asyncio.create_task(agent.handle(question))]
        try:
            await asyncio.wait_for(model.reached[1].wait(), 5)
            agent.forget(20)  # A privacy control elsewhere: what they said before it goes unanswered.
            detail = message(DETAIL)
            tasks.append(asyncio.create_task(agent.handle(detail)))
            await until(lambda: tasks[1].done() or detail.id in agent.replying)
            model.hold[1].set()
            await asyncio.wait_for(asyncio.gather(*tasks), 5)
            detail.reply.assert_not_awaited()
            question.reply.assert_not_awaited()
            assert not saved(calls) and all(burst_of(context) == [] for _, context in model.requests)
        finally:
            model.hold[1].set()
            await finish(fri, tasks)
    asyncio.run(scenario())


@pytest.mark.parametrize('how', ['as the line', 'in other words'])
def test_a_gene_control_is_never_let_in_as_a_line(monkeypatch, tmp_path, how):
    async def scenario():
        fri, agent, _, _, _, message, _, _ = environment(monkeypatch, tmp_path, channel_id=1)
        message = members(message)
        if how != 'after a line':
            no_debounce(monkeypatch)  # Its turn is under way: the control would have to come in as a line.
        def model_skips(text, context):  # Given the chance, the model asks Gene to skip.
            if 'action_result' in context or 'skip the track rn' not in burst_of(context):
                return {'reply': ANSWER}
            return {'action': {'kind': 'gene_command', 'action': 'skip', 'argument': ''}}
        model = Model(fri, tmp_path, model_skips, waits={1: 'before'})
        api = fri.api
        async def offered(method, path, payload=None):
            if path == '/controls/catalog':
                return {'actions': ['skip']}
            return await api(method, path, payload)
        fri.api = offered
        execute = AsyncMock(return_value={'done': True, 'output': 'skipped'})
        monkeypatch.setattr(Actions, 'execute', execute)
        question = message(QUESTION)
        tasks = [asyncio.create_task(agent.handle(question))]
        try:
            await asyncio.wait_for(model.reached[1].wait(), 5)
            if how == 'after a line':  # A line reopened its burst, still gathering: the control can't join that either.
                detail = message(DETAIL)
                tasks.append(asyncio.create_task(agent.handle(detail)))
                await until(lambda: tasks[-1].done() or agent.bursts.group(detail) is not None)
            control = message('skip the track rn' if how == 'in other words' else 'skip track')
            tasks.append(asyncio.create_task(agent.handle(control)))
            await until(lambda: tasks[-1].done() or control.id in agent.replying or
                        agent.bursts.group(control) is not None)
            model.hold[1].set()
            await asyncio.wait_for(asyncio.gather(*tasks), 10)
            execute.assert_not_awaited()
            control.reply.assert_not_awaited()
            assert all(control.content not in burst_of(context) for _, context in model.requests)
            assert [burst_of(context) for _, context in model.requests][-1] == (
                [QUESTION, DETAIL] if how == 'after a line' else [])
        finally:
            model.hold[1].set()
            await finish(fri, tasks)
    asyncio.run(scenario())
