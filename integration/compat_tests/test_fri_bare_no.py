"""A bare "no" to Fri's own question is an answer for the reply model, not the fixed cancellation line.

Everything runs through the real admission path (Agent.handle) with the in-repo controller and a scripted reply model.
"""
import asyncio
import json
import time
from types import SimpleNamespace

import httpx
import pytest

from compat_tests.mention_helpers import environment
from compat_tests.test_fri_chat import response_event
from compat_tests.test_fri_continuity import arm, origin
from compat_tests.test_fri_times import call_event, delivered, shown
from compat_tests.test_fri_unsend import no_debounce
from fri.fri_chat import Chat
from fri.fri_errors import UNREACHABLE, ControllerRejected, ControllerUnavailable
from fri.state.control_store import Controls
from fri.state.fri_operation_store import LIMIT

DROPPED = 'alright, dropped that pending request.'
ANSWERS = ['no', 'nah', 'nope', 'No.', 'nope!', 'fri no', 'ok no', 'nah thanks', 'no please']
CANCELLATIONS = ['stop', 'cancel', 'never mind', 'nvm', 'forget it', 'leave it', 'hold on', 'not now',
                 "don't play that", 'no, never mind', 'nah cancel', 'no stop']
TITLES = ['Hold On by Wilson Phillips', 'Nevermind by Nirvana', 'no diggity', 'stop making sense']
REQUESTS = {'play': 'fri play some music', 'volume': 'fri change the volume', 'web': 'fri look up the match score'}
QUESTIONS = {'play': 'what song do you want?', 'volume': 'which one?', 'web': 'which one?'}
CASES = [(text, goal) for goal in ('play', 'volume', 'web') for text in ANSWERS]


async def world(monkeypatch, tmp_path, answer=None):
    """answer(request) -> the reply model's fields, or {'action': {...}} for a tool call. Default: a plain reply."""
    fri, agent, store, controller, _, message, calls, _ = environment(monkeypatch, tmp_path, channel_id=1)
    no_debounce(monkeypatch)
    fri.data = tmp_path
    fri.capabilities = frozenset((await fri.api('GET', '/fri/contract'))['capabilities'])
    Controls(store).poll(['play', 'volume'])  # Gene offers both, so clarify offers every goal.
    sent = []
    answer = answer or (lambda request: {'reply': f'reply to {said(request)}'})

    def handler(request):
        sent.append(json.loads(request.content))
        fields = answer(sent[-1])
        if 'action' in fields:
            call = fields['action']
            return httpx.Response(200, text='data: '+json.dumps(call_event(call['kind'],
                {k: v for k, v in call.items() if k != 'kind'}))+'\n\n')
        body = {'response_kind': 'reply', 'allow_closing': False, 'reaction': None, 'reply': '',
                'request_draft': None, 'notes': [], **fields}
        return httpx.Response(200, text='data: '+json.dumps(response_event(content=json.dumps(body)))+'\n\n')
    fri.chat = Chat(SimpleNamespace(access_token=lambda: 'fictional'), httpx.MockTransport(handler))
    del fri.chat_once
    return SimpleNamespace(fri=fri, agent=agent, store=store, controller=controller, message=message, calls=calls, sent=sent)


def asking(w, goal='play', age=60):
    """Fri's pending question after the member's request `age` seconds ago; the reference a reply to it carries."""
    asked = w.message(REQUESTS[goal], age=age)
    body = origin(goal=goal, text=asked.content)
    arm(w.store, {**body, 'source': {**body['source'], 'id': str(asked.id)}}, topic='match score' if goal == 'web' else '')
    question = w.message(QUESTIONS[goal], user=99, age=age/2)
    return SimpleNamespace(message_id=question.id, resolved=question, channel_id=1)


async def say(w, text, reference=None):
    event = w.message(text)
    event.reference = reference
    texts = delivered(event)
    await w.agent.handle(event)
    await asyncio.gather(*w.agent.saved_turns.tasks)
    return texts


def said(request):
    """The member's message in a request, or None for a tool's follow-up request."""
    try:
        return shown(request)['message']
    except (KeyError, IndexError, TypeError, ValueError):
        return None


def pending(w):
    return w.store.chat_context('123', 'public:1', '20')['pending']


def offered(request):
    return [tool.get('name') for tool in request['tools']]


def saves(w):
    return [path for path, _ in w.calls].count('/chat/turn')


def use_all_operations(w):
    with w.store.connection() as db:
        db.executemany('INSERT INTO fri_operation_admissions VALUES (?,?,?,?,?)',
                       [(f'used-{n}', '20', '123', time.time(), '') for n in range(LIMIT)])


async def next_message_is_ordinary(w):
    """The member's next ordinary message reaches the model and gets its reply: no question was left behind."""
    before = len(w.sent)
    texts = await say(w, 'fri how are you')
    assert len(w.sent) == before+1 and shown(w.sent[-1])['message'] == 'fri how are you'
    assert shown(w.sent[-1])['pending_request'] is None
    assert texts == ['reply to fri how are you']


# N2(a): the answer reaches the reply model.

@pytest.mark.parametrize('text,goal', CASES)
def test_a_bare_no_to_fris_question_reaches_the_model(monkeypatch, tmp_path, text, goal):
    async def scenario():
        w = await world(monkeypatch, tmp_path)
        try:
            texts = await say(w, text, asking(w, goal))
            assert len(w.sent) == 1 and shown(w.sent[0])['message'] == text
            assert 'clarify' not in offered(w.sent[0]) and 'clarify' not in shown(w.sent[0])['available_actions']
            assert texts == ['reply to '+text] and DROPPED not in texts
            assert saves(w) == 1 and pending(w) is None
        finally:
            await w.fri.close()
    asyncio.run(scenario())


# N2(a) extra and N2(f): an unaddressed bare "no" inside Fri's follow-up window.

@pytest.mark.parametrize('asked', [True, False], ids=['question-pending', 'nothing-pending'])
def test_an_unaddressed_no_in_the_follow_up_window(monkeypatch, tmp_path, asked):
    async def scenario():
        w = await world(monkeypatch, tmp_path)
        try:
            if asked:
                asking(w)
            w.agent.active[(1, 20)] = time.time()+300  # Fri's follow-up window, as after its question.
            w.agent.active_origin.pop((1, 20), None)
            texts = await say(w, 'no')
            assert len(w.sent) == 1 and shown(w.sent[0])['message'] == 'no'
            assert texts == ['reply to no'] and pending(w) is None
            if asked:  # An answer to Fri's question isn't an overheard follow-up.
                assert 'unaddressed_followup' not in shown(w.sent[0])
                assert 'clarify' not in offered(w.sent[0])
            else:  # As on the base.
                assert shown(w.sent[0])['unaddressed_followup'] is True
                assert 'clarify' in offered(w.sent[0])
        finally:
            await w.fri.close()
    asyncio.run(scenario())


# N2(b): whatever the answer turn does, it leaves no question pending.

def test_an_answer_that_tries_to_ask_again_leaves_nothing_pending(monkeypatch, tmp_path):
    async def scenario():
        def answer(request):  # The answer turn's first request asks the same question again.
            if said(request) == 'no' and all(shown_message != 'no' for shown_message in map(said, w.sent[:-1])):
                return {'action': {'kind': 'clarify', 'goal': 'play', 'topic': '', 'question': QUESTIONS['play']}}
            return {'reply': f'reply to {said(request)}'}
        w = await world(monkeypatch, tmp_path, answer)
        try:
            await say(w, 'no', asking(w))
            assert w.sent and shown(w.sent[0])['message'] == 'no'
            assert 'clarify' not in offered(w.sent[0])
            assert pending(w) is None
            use_all_operations(w)  # The B2 case: a question left behind would need an operations slot.
            await next_message_is_ordinary(w)
        finally:
            await w.fri.close()
    asyncio.run(scenario())


@pytest.mark.parametrize('fields', [{'response_kind': 'quiet'}, {'response_kind': 'reply', 'reply': ''}],
                         ids=['quiet', 'invalid'])
def test_a_quiet_or_invalid_answer_leaves_nothing_pending(monkeypatch, tmp_path, fields):
    async def scenario():
        w = await world(monkeypatch, tmp_path, lambda request: (
            fields if said(request) == 'no' else {'reply': f'reply to {said(request)}'}))
        try:
            await say(w, 'no', asking(w))
            assert w.sent and shown(w.sent[0])['message'] == 'no'
            assert pending(w) is None
            use_all_operations(w)  # A question left behind would need an operations slot.
            await next_message_is_ordinary(w)
        finally:
            await w.fri.close()
    asyncio.run(scenario())


def test_an_answer_with_the_operations_allowance_full_still_reaches_the_model(monkeypatch, tmp_path):
    async def scenario():
        w = await world(monkeypatch, tmp_path)
        try:
            reference = asking(w)
            use_all_operations(w)
            texts = await say(w, 'no', reference)
            assert len(w.sent) == 1 and shown(w.sent[0])['message'] == 'no'
            assert texts == ['reply to no'] and pending(w) is None
            await next_message_is_ordinary(w)
        finally:
            await w.fri.close()
    asyncio.run(scenario())


@pytest.mark.parametrize('refused', ['/chat/turn', '/chat/turn/check'])
def test_an_answer_whose_save_is_refused_leaves_nothing_pending(monkeypatch, tmp_path, refused):
    async def scenario():
        w = await world(monkeypatch, tmp_path)
        controller, refusals = w.fri.api, []

        async def api(method, path, body=None):
            if path == refused and not refusals and w.sent:  # The answer turn's own check or save.
                refusals.append(path)
                raise ControllerRejected('refused for this test')
            return await controller(method, path, body)
        w.fri.api = api
        try:
            texts = await say(w, 'no', asking(w))
            assert refusals == [refused]
            assert w.sent and shown(w.sent[0])['message'] == 'no'
            assert texts != [DROPPED] and pending(w) is None
            use_all_operations(w)  # A question left behind would need an operations slot.
            await next_message_is_ordinary(w)
        finally:
            await w.fri.close()
    asyncio.run(scenario())


# N2(g) (and N2(b) case 5): the social allowance refuses the answer turn.

def test_an_answer_refused_by_the_social_allowance_gets_the_fixed_line(monkeypatch, tmp_path):
    async def scenario():
        w = await world(monkeypatch, tmp_path)
        try:
            reference = asking(w)
            with w.store.connection() as db:  # Cooling down: the allowance is used up.
                db.execute('INSERT INTO agent_sessions VALUES (?,?,?,?,?)',
                           ('20', 'public', time.time()-60, 3, time.time()+600))

            def session():
                with w.store.connection() as db:
                    return tuple(db.execute('SELECT * FROM agent_sessions WHERE user_id=?', ('20',)).fetchone())
            spent = session()
            texts = await say(w, 'no', reference)
            assert [path for path, _ in w.calls].count('/agent/admit') == 1
            assert session() == spent  # Nothing extra spent.
            assert w.sent == [] and texts == [DROPPED] and pending(w) is None
        finally:
            await w.fri.close()
    asyncio.run(scenario())


def fill_allowance(w):
    """The member's public allowance at its boundary: the next admission starts the cooldown (AgentStore.admit_in)."""
    for _ in range(w.controller.state()['config']['public_turns']):
        assert w.controller.admit('20', 'public', '123')['allowed']
    with w.store.connection() as db:
        row = db.execute('SELECT turns, until FROM agent_sessions WHERE user_id=?', ('20',)).fetchone()
    assert tuple(row) == (w.controller.state()['config']['public_turns'], 0)


def allowance(w):
    """The allowance state a refused admission leaves: turns spent, cooling down, and no mention grant."""
    with w.store.connection() as db:
        row = db.execute('SELECT turns, until FROM agent_sessions WHERE user_id=? AND space=?', ('20', 'public')).fetchone()
        grants = db.execute('SELECT COUNT(*) FROM mention_grants').fetchone()[0]
    return {'turns': row['turns'], 'cooling_down': row['until'] > time.time(), 'grants': grants}


async def refused_ordinary(monkeypatch, tmp_path, text):
    """The reference: an ordinary message refused at the same boundary in a second world, with nothing pending."""
    w = await world(monkeypatch, tmp_path/'reference')
    try:
        fill_allowance(w)
        await say(w, text)
        assert w.sent == []  # Refused, as the answered "no" is.
        return allowance(w)
    finally:
        await w.fri.close()


@pytest.mark.parametrize('text,admission,reference', [('no', '/agent/admit', 'fri hey'),
                                                      ('<@99> no', '/chat/mentions/admit', '<@99> hey')],
                         ids=['social', 'mention'])
def test_an_answer_at_the_full_allowance_boundary_gets_the_fixed_line(monkeypatch, tmp_path, text, admission, reference):
    async def scenario():
        (tmp_path/'reference').mkdir()
        expected = await refused_ordinary(monkeypatch, tmp_path, reference)
        w = await world(monkeypatch, tmp_path)
        try:
            question = asking(w)
            fill_allowance(w)
            texts = await say(w, text, question if admission == '/agent/admit' else None)
            assert [path for path, _ in w.calls].count(admission) == 1
            assert w.sent == [] and texts == [DROPPED] and pending(w) is None
            assert allowance(w) == expected  # Spent exactly as any refused message.
        finally:
            await w.fri.close()
    asyncio.run(scenario())


def test_an_answer_in_a_ping_with_the_allowance_free_reaches_the_model(monkeypatch, tmp_path):
    async def scenario():
        w = await world(monkeypatch, tmp_path)
        try:
            asking(w)
            texts = await say(w, '<@99> no')
            assert [path for path, _ in w.calls].count('/chat/mentions/admit') == 1
            assert len(w.sent) == 1 and shown(w.sent[0])['message'] == 'no'  # The ping's words, without the mention.
            assert 'clarify' not in offered(w.sent[0])
            assert texts == ['reply to no'] and pending(w) is None
        finally:
            await w.fri.close()
    asyncio.run(scenario())


# N2(c): unchanged from the base.

@pytest.mark.parametrize('text', CANCELLATIONS)
def test_a_cancellation_still_gets_the_fixed_line(monkeypatch, tmp_path, text):
    async def scenario():
        w = await world(monkeypatch, tmp_path)
        try:
            texts = await say(w, text, asking(w))
            assert w.sent == [] and texts == [DROPPED] and pending(w) is None
        finally:
            await w.fri.close()
    asyncio.run(scenario())


@pytest.mark.parametrize('text', TITLES)
def test_a_song_title_still_answers_the_play_question(monkeypatch, tmp_path, text):
    async def scenario():
        w = await world(monkeypatch, tmp_path)
        try:
            texts = await say(w, text, asking(w))
            assert w.sent and shown(w.sent[0])['message'] == text
            assert shown(w.sent[0])['pending_request']['goal'] == 'play'
            assert DROPPED not in texts
        finally:
            await w.fri.close()
    asyncio.run(scenario())


def test_a_bare_no_with_nothing_pending_is_an_ordinary_turn(monkeypatch, tmp_path):
    async def scenario():
        w = await world(monkeypatch, tmp_path)
        try:
            texts = await say(w, 'fri no')
            assert len(w.sent) == 1 and 'clarify' in offered(w.sent[0])
            assert shown(w.sent[0])['pending_request'] is None and texts == ['reply to fri no']
        finally:
            await w.fri.close()
    asyncio.run(scenario())


def test_a_bare_no_older_than_the_question_cancels_nothing(monkeypatch, tmp_path):
    async def scenario():
        w = await world(monkeypatch, tmp_path)
        try:
            event = w.message('fri no', age=20)
            asking(w, age=10)  # The question comes from a request newer than the "no": nothing is cancelled.
            texts = delivered(event)
            await w.agent.handle(event)
            await asyncio.gather(*w.agent.saved_turns.tasks)
            # As on the base: the controller refuses to continue the question with it, which stays pending.
            assert w.sent == [] and texts == ['{"detail":"there is no current accepted request to continue"}']
            assert pending(w)['goal'] == 'play'
        finally:
            await w.fri.close()
    asyncio.run(scenario())


# N2(d): the B3 case, an outage exactly at the cancel write (unchanged).

def test_an_outage_at_the_cancel_write_keeps_the_question(monkeypatch, tmp_path):
    async def scenario():
        w = await world(monkeypatch, tmp_path)
        controller, failed = w.fri.api, []

        async def api(method, path, body=None):
            if path == '/chat/pending/cancel' and not failed:
                failed.append(path)
                raise ControllerUnavailable(UNREACHABLE)
            return await controller(method, path, body)
        w.fri.api = api
        try:
            texts = await say(w, 'no', asking(w))
            assert failed and w.sent == [] and texts == [UNREACHABLE]
            assert pending(w)['goal'] == 'play'
        finally:
            await w.fri.close()
    asyncio.run(scenario())


# N2(e): a bare "no" while Fri is still replying to the same member (unchanged).

def test_a_bare_no_while_fri_is_replying_gets_the_fixed_line_once(monkeypatch, tmp_path):
    async def scenario():
        w = await world(monkeypatch, tmp_path)
        try:
            reference = asking(w)
            event = w.message('no')
            event.reference = reference
            texts = delivered(event)
            w.fri.busy.add(20)
            try:
                await w.agent.handle(event)
            finally:
                w.fri.busy.discard(20)
            assert w.sent == [] and texts == [DROPPED] and pending(w) is None
            await next_message_is_ordinary(w)
            await asyncio.sleep(0.05)
            assert all(shown(request)['message'] != 'no' for request in w.sent)
            assert texts == [DROPPED] and event.reply.await_count == 1
        finally:
            await w.fri.close()
    asyncio.run(scenario())


# N2(h): a second bare "no" after an answered one is a bare "no" with nothing pending.

def test_a_second_bare_no_is_an_ordinary_turn(monkeypatch, tmp_path):
    async def scenario():
        w = await world(monkeypatch, tmp_path)
        try:
            reference = asking(w)
            await say(w, 'no', reference)
            assert pending(w) is None
            before = len(w.sent)
            texts = await say(w, 'no', reference)
            assert len(w.sent) == before+1 and shown(w.sent[-1])['message'] == 'no'
            assert 'clarify' in offered(w.sent[-1]) and shown(w.sent[-1])['pending_request'] is None
            assert texts == ['reply to no']
        finally:
            await w.fri.close()
    asyncio.run(scenario())
