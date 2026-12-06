"""A short line a member adds while Fri composes (round-2 MA2): the turn it joins answers both, once."""

import asyncio
import copy
import datetime as dt
from types import SimpleNamespace
from unittest.mock import AsyncMock

import discord
import pytest

from compat_tests.test_fri_mentions import environment
from compat_tests.test_fri_timing import no_debounce
from fri.fri_actions import Actions
from fri.fri_chat import ChatResult
from fri.fri_context import discord_source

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
def test_a_short_line_sent_while_fri_composes_is_answered_with_the_question_once(monkeypatch, tmp_path, line):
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
            assert len(model.requests) == 1  # One model request...
            text, context = model.requests[0]
            assert text == line and burst_of(context) == [QUESTION, line]  # ...that reads both lines...
            detail.reply.assert_awaited_once()  # ...and one reply, to the newest line, as for any burst.
            assert detail.reply.await_args.args[0] == ANSWER
            question.reply.assert_not_awaited()
            [turn] = saved(calls)
            assert [row['source']['id'] for row in turn['burst']] == [str(question.id), str(detail.id)]
            assert sum(path == '/agent/admit' for path, _ in calls) == 1  # One exchange, one allowance.
            assert context['fence']['actions'].reopened  # A reopened burst completes no request.
            assert counted(agent) == ANSWERED  # Answered by the turn for both, not left quiet by its own (fri #189).
        finally:
            await finish(fri, tasks)
    asyncio.run(scenario())


def test_a_short_line_after_the_request_went_out_is_answered_on_its_own_once_the_reply_is_saved(monkeypatch, tmp_path):
    async def scenario():
        fri, agent, _, _, _, message, calls, _ = environment(monkeypatch, tmp_path, channel_id=1)
        message = members(message)
        no_debounce(monkeypatch)
        model = Model(fri, tmp_path, {'reply': ANSWER}, {'response_kind': 'quiet', 'reply': ''}, waits={1: 'after'})
        question = message(QUESTION)
        tasks = [asyncio.create_task(agent.handle(question))]
        try:
            await asyncio.wait_for(model.reached[1].wait(), 5)  # Its request went out without the line.
            detail = message(DETAIL)
            tasks.append(asyncio.create_task(agent.handle(detail)))
            await until(lambda: tasks[1].done() or detail.id in agent.replying)
            model.hold[1].set()
            await asyncio.wait_for(asyncio.gather(*tasks), 5)
            assert len(model.requests) == 2
            (first, before), (second, after) = model.requests
            assert first == QUESTION and burst_of(before) == []
            assert DETAIL not in [row['text'] for row in before['recent']]
            # Answered on its own after the first reply was delivered and saved, and allowed to stay quiet.
            assert second == DETAIL and burst_of(after) == []
            assert not after['force_text_reply'] and after['acknowledgments_enabled']
            assert [turn['response_kind'] for turn in saved(calls)] == ['reply', 'quiet']
            question.reply.assert_awaited_once()
            detail.reply.assert_not_awaited()  # Quiet, and no "still on your last one" notice while it waited.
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


@pytest.mark.parametrize('change', ['deleted', 'edited'])
def test_a_line_taken_back_before_the_turn_commits_leaves_the_question_answered_alone(monkeypatch, tmp_path, change):
    async def scenario():
        fri, agent, _, _, channel, message, calls, rows = environment(monkeypatch, tmp_path, channel_id=1)
        message = members(message)
        model = Model(fri, tmp_path, waits={1: 'before'})
        question = message(QUESTION)
        tasks = [asyncio.create_task(agent.handle(question))]  # The usual 1.5 s wait for the rest of a burst.
        try:
            await asyncio.wait_for(model.reached[1].wait(), 5)
            detail = message(DETAIL)
            tasks.append(asyncio.create_task(agent.handle(detail)))
            await until(lambda: tasks[1].done() or agent.bursts.group(detail) is not None)  # Gathering.
            if change == 'deleted':
                deleted(channel, rows, detail)
                agent.unsend(1, [detail.id])
            else:
                agent.edit(1, edited(rows, detail))
            model.hold[1].set()
            await asyncio.wait_for(asyncio.gather(*tasks), 10)
            detail.reply.assert_not_awaited()
            question.reply.assert_awaited_once()
            assert question.reply.await_args.args[0] == ANSWER or change == 'edited'
            assert all(DETAIL not in burst_of(context) for _, context in model.requests)
            assert not any(DETAIL in [row['text'] for row in context['recent']] for _, context in model.requests)
            assert all(turn['source']['id'] == str(question.id) for turn in saved(calls))
            # Counted once, by its own turn: not settled as "message changed" when the line's burst was voided.
            kinds, handling, outcomes = counted(agent)
            assert kinds == {'name': 1} and not handling and not outcomes['quiet']
            assert outcomes['answered'] == 1 or change == 'edited' and sum(outcomes['told_why'].values()) == 1
        finally:
            model.hold[1].set()
            await finish(fri, tasks)
    asyncio.run(scenario())


@pytest.mark.parametrize('change', ['deleted', 'edited'])
def test_a_line_taken_back_while_its_turn_composes_is_neither_answered_nor_saved(monkeypatch, tmp_path, change):
    async def scenario():
        fri, agent, _, _, channel, message, calls, rows = environment(monkeypatch, tmp_path, channel_id=1)
        message = members(message)
        no_debounce(monkeypatch)
        model = Model(fri, tmp_path, waits={1: 'before', 2: 'after'})
        question = message(QUESTION)
        tasks = [asyncio.create_task(agent.handle(question))]
        try:
            await asyncio.wait_for(model.reached[1].wait(), 5)
            detail = message(DETAIL)
            tasks.append(asyncio.create_task(agent.handle(detail)))
            await until(lambda: tasks[1].done() or detail.id in agent.replying)
            model.hold[1].set()
            await asyncio.wait_for(model.reached[2].wait(), 5)  # The turn for both, its request out.
            if change == 'deleted':
                deleted(channel, rows, detail)
                agent.unsend(1, [detail.id])
            else:
                agent.edit(1, edited(rows, detail))
            model.hold[2].set()
            await asyncio.wait_for(asyncio.gather(*tasks), 5)
            assert len(model.requests) == 1 and burst_of(model.requests[0][1]) == [QUESTION, DETAIL]
            assert not saved(calls)  # Nothing it made of the line is kept...
            assert all(call.args[0] != ANSWER for call in detail.reply.await_args_list)  # ...or said.
            assert str(detail.id) in agent.withdrawn or detail.id in agent.unsent
            # Ask again, said where it still stands: on the line if edited, else on the question it was added to.
            told = question if change == 'deleted' else detail
            told.reply.assert_awaited_once()
            assert 'changed' in told.reply.await_args.args[0]
            if change == 'deleted':
                detail.reply.assert_not_awaited()
            else:
                question.reply.assert_not_awaited()
        finally:
            for hold in model.hold.values():
                hold.set()
            await finish(fri, tasks)
    asyncio.run(scenario())


def test_a_question_edited_after_a_line_joined_drops_the_line_and_is_answered_as_edited(monkeypatch, tmp_path):
    async def scenario():
        fri, agent, _, _, _, message, _, rows = environment(monkeypatch, tmp_path, channel_id=1)
        message = members(message)
        model = Model(fri, tmp_path, waits={1: 'before'})
        question = message(QUESTION)
        tasks = [asyncio.create_task(agent.handle(question))]
        try:
            await asyncio.wait_for(model.reached[1].wait(), 5)
            detail = message(DETAIL)
            tasks.append(asyncio.create_task(agent.handle(detail)))
            await until(lambda: tasks[1].done() or agent.bursts.group(detail) is not None)
            agent.edit(1, edited(rows, question, 'fri whats a good starter modpack'))  # The line was let in for that.
            assert agent.bursts.group(detail) is None
            model.hold[1].set()
            await asyncio.wait_for(asyncio.gather(*tasks), 10)
            await until(lambda: not agent.reruns, 10)  # Answered again as it reads now (see Agent.rerun).
            detail.reply.assert_not_awaited()
            assert all(DETAIL not in burst_of(context) for _, context in model.requests)
            assert [text for text, _ in model.requests][-1] == 'fri whats a good starter modpack'
        finally:
            model.hold[1].set()
            await finish(fri, tasks)
    asyncio.run(scenario())


def test_only_one_line_is_answered_after_the_turn_it_followed(monkeypatch, tmp_path):
    async def scenario():
        fri, agent, _, _, _, message, _, _ = environment(monkeypatch, tmp_path, channel_id=1)
        message = members(message)
        model = Model(fri, tmp_path, {'reply': ANSWER}, {'response_kind': 'quiet', 'reply': ''}, waits={1: 'after'})
        question = message(QUESTION)
        tasks = [asyncio.create_task(agent.handle(question))]
        try:
            await asyncio.wait_for(model.reached[1].wait(), 5)
            detail = message(DETAIL)
            tasks.append(asyncio.create_task(agent.handle(detail)))
            await asyncio.sleep(1.7)  # Its burst taken: a later line can't join it.
            again = message('or 1.20 idk')
            tasks.append(asyncio.create_task(agent.handle(again)))
            await until(lambda: tasks[2].done())  # Not let in: one follow-up already.
            model.hold[1].set()
            await asyncio.wait_for(asyncio.gather(*tasks), 10)
            assert [text for text, _ in model.requests] == [QUESTION, DETAIL]
            again.reply.assert_not_awaited()
        finally:
            model.hold[1].set()
            await finish(fri, tasks)
    asyncio.run(scenario())


def test_a_reopened_burst_completes_no_request(monkeypatch, tmp_path):
    fri, agent, _, _, _, message, _, _ = environment(monkeypatch, tmp_path, channel_id=1)
    play, song = message('fri play'), message('never gonna give you up')
    actions = Actions(agent, 20, 1, True)
    actions.event, actions.revision = song, 0
    actions.conversation = {'message_burst': [{'source': discord_source(event).model_dump(), 'text': event.content}
                                              for event in (play, song)]}
    action = {'action': 'play', 'argument': song.content}
    assert actions.burst_permission(action)  # An ordinary burst: the narrow split play/volume handoff.
    actions.reopened = True  # A line let in while Fri composed: no new authority from it.
    assert actions.burst_permission(action) is None



def test_a_question_that_waited_out_its_turn_after_a_line_joined_says_nothing_of_its_own(monkeypatch, tmp_path):
    async def scenario():
        fri, agent, _, _, _, message, calls, _ = environment(monkeypatch, tmp_path, channel_id=1)
        message = members(message)
        no_debounce(monkeypatch)
        monkeypatch.setattr('fri.fri_agent.QUEUE_SECONDS', 3)
        model = Model(fri, tmp_path)
        agent.turns.take(20, 1)  # Another reply of theirs (a panel's, say) holds their turn.
        question = message(QUESTION, age=2.5)  # Its queue deadline passes while it waits; the line's doesn't.
        tasks = [asyncio.create_task(agent.handle(question))]
        try:
            await until(lambda: question.id in agent.replying)
            detail = message(DETAIL)
            tasks.append(asyncio.create_task(agent.handle(detail)))
            await until(lambda: tasks[1].done() or detail.id in agent.replying)
            await asyncio.wait_for(tasks[0], 5)  # Past its deadline, after the line joined: no stale notice.
            question.reply.assert_not_awaited()
            agent.turns.release(20)
            await asyncio.wait_for(asyncio.gather(*tasks), 5)
            [(text, context)] = model.requests
            assert text == DETAIL and burst_of(context) == [QUESTION, DETAIL]
            detail.reply.assert_awaited_once()
            assert len(saved(calls)) == 1
            assert counted(agent) == ANSWERED
        finally:
            await finish(fri, tasks)
    asyncio.run(scenario())


@pytest.mark.parametrize('how', ['as the line', 'after a line', 'in other words'])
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


@pytest.mark.parametrize('change', ['deleted', 'edited'])
@pytest.mark.parametrize('stage', ['gathering', 'its turn composing'])
def test_a_line_taken_back_after_the_question_gave_way_leaves_the_question_answered_alone_once(
        monkeypatch, tmp_path, change, stage):
    async def scenario():
        fri, agent, _, _, channel, message, calls, rows = environment(monkeypatch, tmp_path, channel_id=1)
        message = members(message)
        if stage == 'its turn composing':
            no_debounce(monkeypatch)
        model = Model(fri, tmp_path, waits={1: 'before', 2: 'before'})
        question = message(QUESTION)
        tasks = [asyncio.create_task(agent.handle(question))]
        try:
            await asyncio.wait_for(model.reached[1].wait(), 5)
            detail = message(DETAIL)
            tasks.append(asyncio.create_task(agent.handle(detail)))
            await until(lambda: tasks[1].done() or detail.id in agent.replying or
                        agent.bursts.group(detail) is not None)
            model.hold[1].set()
            await asyncio.wait_for(tasks[0], 5)  # The question gave way to the burst the line reopened.
            question.reply.assert_not_awaited()
            if stage == 'its turn composing':  # That burst's turn, before its request.
                await asyncio.wait_for(model.reached[2].wait(), 5)
            if change == 'deleted':
                deleted(channel, rows, detail)
                agent.unsend(1, [detail.id])
            else:
                agent.edit(1, edited(rows, detail))
            model.hold[2].set()
            await asyncio.wait_for(asyncio.gather(*tasks), 10)
            await until(lambda: not agent.reruns)
            question.reply.assert_awaited_once()  # Answered alone after all, once...
            assert question.reply.await_args.args[0] == ANSWER
            detail.reply.assert_not_awaited()  # ...and nothing for the line, not even a notice.
            assert [text for text, _ in model.requests] == [QUESTION]  # Its words never reached the model.
            assert burst_of(model.requests[0][1]) == []
            assert all(row['id'] != str(detail.id) for row in model.requests[0][1]['recent'])
            [turn] = saved(calls)
            assert turn['source']['id'] == str(question.id) and not turn['burst']
            assert counted(agent) == ANSWERED  # Its recovery counts it, once (fri #189).
        finally:
            for hold in model.hold.values():
                hold.set()
            await finish(fri, tasks)
    asyncio.run(scenario())


@pytest.mark.parametrize('end', ['question deleted while gathering', 'question deleted while composing',
                                 'turn for both stays quiet'])
def test_a_question_that_gave_way_is_counted_once_however_the_turn_for_both_ends(monkeypatch, tmp_path, end):
    async def scenario():
        fri, agent, _, _, channel, message, _, rows = environment(monkeypatch, tmp_path, channel_id=1)
        message = members(message)
        if end != 'question deleted while gathering':
            no_debounce(monkeypatch)
        # The question's own request never goes out (it gives way), so the turn for both gets the first result.
        model = Model(fri, tmp_path, {'response_kind': 'quiet', 'reply': ''}, waits={1: 'before', 2: 'before'})
        question = message(QUESTION)
        tasks = [asyncio.create_task(agent.handle(question))]
        try:
            await asyncio.wait_for(model.reached[1].wait(), 5)
            detail = message(DETAIL)
            tasks.append(asyncio.create_task(agent.handle(detail)))
            await until(lambda: tasks[1].done() or detail.id in agent.replying or
                        agent.bursts.group(detail) is not None)
            model.hold[1].set()
            await asyncio.wait_for(tasks[0], 5)  # It gave way: the burst the line reopened counts it now.
            assert agent.ledger.snapshot()['in_flight'] == 1
            if end == 'question deleted while composing':
                await asyncio.wait_for(model.reached[2].wait(), 5)
            if end.startswith('question deleted'):  # Voided, and nothing answers the question now.
                deleted(channel, rows, question)
                agent.unsend(1, [question.id])
            model.hold[2].set()
            await asyncio.wait_for(asyncio.gather(*tasks), 10)
            await until(lambda: not agent.reruns)
            question.reply.assert_not_awaited()
            detail.reply.assert_not_awaited()
            reason = 'chose quiet' if end == 'turn for both stays quiet' else 'message deleted'
            assert counted(agent) == ({'name': 1}, 0, {'answered': 0, 'told_why': {}, 'quiet': {reason: 1},
                                                       'withheld': {}})
        finally:
            for hold in model.hold.values():
                hold.set()
            await finish(fri, tasks)
    asyncio.run(scenario())


def test_one_exchange_spends_one_allowance_when_a_line_joins_during_its_admission(monkeypatch, tmp_path):
    async def scenario():
        fri, agent, _, _, _, message, calls, _ = environment(monkeypatch, tmp_path, channel_id=1)
        message = members(message)
        no_debounce(monkeypatch)
        model = Model(fri, tmp_path)
        reached, hold = asyncio.Event(), asyncio.Event()
        api, first = fri.api, [True]
        async def paused(method, path, payload=None):  # The question's admission answer is on its way back.
            result = await api(method, path, payload)
            if path == '/agent/admit' and first[0]:
                first[0] = False
                reached.set()
                await hold.wait()
            return result
        fri.api = paused
        question = message(QUESTION)
        tasks = [asyncio.create_task(agent.handle(question))]
        try:
            await asyncio.wait_for(reached.wait(), 5)
            detail = message(DETAIL)
            tasks.append(asyncio.create_task(agent.handle(detail)))
            await until(lambda: tasks[1].done() or detail.id in agent.replying)
            hold.set()
            await asyncio.wait_for(asyncio.gather(*tasks), 5)
            [(text, context)] = model.requests
            assert text == DETAIL and burst_of(context) == [QUESTION, DETAIL]
            assert sum(path == '/agent/admit' for path, _ in calls) == 1
        finally:
            hold.set()
            await finish(fri, tasks)
    asyncio.run(scenario())


def test_a_line_and_a_reply_added_to_a_question_spend_one_allowance(monkeypatch, tmp_path):
    async def scenario():
        fri, agent, _, _, _, message, calls, _ = environment(monkeypatch, tmp_path, channel_id=1)
        message = members(message)
        model = Model(fri, tmp_path, waits={1: 'before'})
        question = message(QUESTION)
        tasks = [asyncio.create_task(agent.handle(question))]
        try:
            await asyncio.wait_for(model.reached[1].wait(), 5)  # Admitted, its allowance spent.
            detail = message(DETAIL)
            tasks.append(asyncio.create_task(agent.handle(detail)))
            await until(lambda: tasks[1].done() or agent.bursts.group(detail) is not None)
            other = message('anyone got a modpack', user=30, age=60)
            reply = message('fri and this one too')  # Spoken to Fri, as a Discord reply: no more lines after it.
            reply.reference = SimpleNamespace(message_id=other.id, channel_id=1, resolved=None)
            tasks.append(asyncio.create_task(agent.handle(reply)))
            await until(lambda: tasks[2].done() or agent.bursts.group(reply) is not None)
            model.hold[1].set()
            await asyncio.wait_for(asyncio.gather(*tasks), 10)
            [(text, context)] = model.requests
            assert burst_of(context) == [QUESTION, DETAIL, reply.content]
            reply.reply.assert_awaited_once()
            assert len(saved(calls)) == 1
            assert sum(path == '/agent/admit' for path, _ in calls) == 1  # One exchange, one allowance.
            assert counted(agent) == ({'name': 2}, 0, {'answered': 2, 'told_why': {}, 'quiet': {}, 'withheld': {}})
        finally:
            model.hold[1].set()
            await finish(fri, tasks)
    asyncio.run(scenario())


def test_a_question_answered_alone_after_all_keeps_its_place_ahead_of_a_newer_one(monkeypatch, tmp_path):
    async def scenario():
        fri, agent, _, _, channel, message, calls, rows = environment(monkeypatch, tmp_path, channel_id=1)
        message = members(message)
        no_debounce(monkeypatch)
        model = Model(fri, tmp_path, waits={1: 'before', 2: 'before'})
        question = message(QUESTION)
        tasks = [asyncio.create_task(agent.handle(question))]
        try:
            await asyncio.wait_for(model.reached[1].wait(), 5)
            detail = message(DETAIL)
            tasks.append(asyncio.create_task(agent.handle(detail)))
            await until(lambda: tasks[1].done() or detail.id in agent.replying)
            model.hold[1].set()
            await asyncio.wait_for(model.reached[2].wait(), 5)  # The question gave way; the turn for both composes.
            deleted(channel, rows, detail)
            agent.unsend(1, [detail.id])
            newer = message('fri what about forge')  # Sent right after: it waits for the question.
            tasks.append(asyncio.create_task(agent.handle(newer)))
            await asyncio.sleep(0.05)
            model.hold[2].set()
            await asyncio.wait_for(asyncio.gather(*tasks), 10)
            await until(lambda: not agent.reruns)
            assert [text for text, _ in model.requests] == [QUESTION, newer.content]
            assert [turn['source']['id'] for turn in saved(calls)] == [str(question.id), str(newer.id)]
            assert question.reply.await_args.args[0] == newer.reply.await_args.args[0] == ANSWER
        finally:
            for hold in model.hold.values():
                hold.set()
            await finish(fri, tasks)
    asyncio.run(scenario())


def test_a_question_whose_recovery_runs_out_of_time_is_told_to_ask_again(monkeypatch, tmp_path):
    async def scenario():
        fri, agent, _, _, channel, message, calls, rows = environment(monkeypatch, tmp_path, channel_id=1)
        message = members(message)
        no_debounce(monkeypatch)
        monkeypatch.setattr('fri.fri_agent.QUEUE_SECONDS', 3)
        model = Model(fri, tmp_path, waits={1: 'before', 2: 'before'})
        question = message(QUESTION)
        tasks = [asyncio.create_task(agent.handle(question))]
        stuck = False
        try:
            await asyncio.wait_for(model.reached[1].wait(), 5)
            detail = message(DETAIL)
            tasks.append(asyncio.create_task(agent.handle(detail)))
            await until(lambda: tasks[1].done() or detail.id in agent.replying)
            model.hold[1].set()
            await asyncio.wait_for(model.reached[2].wait(), 5)
            agent.handling[question.id] += 1  # Something still holds the question, past its deadline.
            stuck = True
            deleted(channel, rows, detail)
            agent.unsend(1, [detail.id])
            model.hold[2].set()
            await asyncio.wait_for(asyncio.gather(*tasks), 5)
            await until(lambda: not agent.reruns, 10)
            question.reply.assert_awaited_once()  # Not silence: the usual "ask again" for a reply that took too long.
            assert question.reply.await_args.args[0] == 'took me too long on that one. ping me again if you still need me.'
            assert not saved(calls) and not model.requests
        finally:
            if stuck:
                agent.handling[question.id] -= 1
            for hold in model.hold.values():
                hold.set()
            await finish(fri, tasks)
    asyncio.run(scenario())


@pytest.mark.parametrize('stage', ['gathering', 'its turn composing'])
def test_a_question_edited_after_it_gave_way_is_answered_again_as_edited(monkeypatch, tmp_path, stage):
    async def scenario():
        fri, agent, _, _, _, message, calls, rows = environment(monkeypatch, tmp_path, channel_id=1)
        message = members(message)
        if stage == 'its turn composing':
            no_debounce(monkeypatch)
        model = Model(fri, tmp_path, waits={1: 'before', 2: 'before'})
        question = message(QUESTION)
        tasks = [asyncio.create_task(agent.handle(question))]
        try:
            await asyncio.wait_for(model.reached[1].wait(), 5)
            detail = message(DETAIL)
            tasks.append(asyncio.create_task(agent.handle(detail)))
            await until(lambda: tasks[1].done() or detail.id in agent.replying or
                        agent.bursts.group(detail) is not None)
            model.hold[1].set()
            await asyncio.wait_for(tasks[0], 5)  # It gave way to the burst the line reopened.
            if stage == 'its turn composing':
                await asyncio.wait_for(model.reached[2].wait(), 5)
            agent.edit(1, edited(rows, question, 'fri whats a good starter modpack'))
            model.hold[2].set()
            await asyncio.wait_for(asyncio.gather(*tasks), 10)
            await until(lambda: not agent.reruns, 10)
            # As if it had never given way: answered again as it reads now (see Agent.rerun), alone, once.
            assert [text for text, _ in model.requests] == ['fri whats a good starter modpack']
            assert burst_of(model.requests[0][1]) == []
            question.reply.assert_awaited_once()
            assert question.reply.await_args.args[0] == ANSWER
            detail.reply.assert_not_awaited()  # No "that changed" notice for the line either.
            [turn] = saved(calls)
            assert turn['source']['id'] == str(question.id)
            assert counted(agent) == ANSWERED  # Kept for its re-run, not settled when it gave way (fri #189).
        finally:
            for hold in model.hold.values():
                hold.set()
            await finish(fri, tasks)
    asyncio.run(scenario())
