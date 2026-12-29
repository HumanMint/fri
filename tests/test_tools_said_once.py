"""A tool's description goes out once, and its list stays the turn's first (synthetic data only)."""

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from test_claude_fallback import (  # noqa: F401 (claude is a fixture)
    REPLY,
    FakeClaude,
    chat,
    claude,
    claude_message,
    completed,
    context,
    message,
    sse,
    tool_stream,
    tool_use,
)
from test_friend_memory import run as in_a_turn
from test_tool_executor import (
    CHANNEL,
    Actions,
    everything,
    old_reminder,
    red_side,
    saved,
    talk,
    tasks,
)

from fri import fri_runner
from fri.agent.tools import TOOLS
from fri.fri_outcomes import fallback, last_run

READ = ('read_recent', {'channel_id': '', 'window': 'recent'})
SEARCH = ('history_search', {**dict.fromkeys(('query', 'author', 'after', 'before', 'has', 'cursor'), ''),
                             'channel_id': '1', 'query': 'lasagna'})
WITHDRAWN = sorted(name for name, spec in TOOLS.items() if spec.persistent_write or spec.revoked_after_private_read)
SECRET = 'words-from-a-private-read'
END = None  # The model's plain reply.
BROKEN = 'not a tool call'  # One nobody can read.


def plan_answers(*steps):
    return [(200, sse() if step is BROKEN else completed() if step is END else tool_stream(step[0], json.dumps(step[1]))) for step in steps]


def answers(provider, *steps, calls):
    """A real Chat whose model gives these answers, a (tool, arguments) or END, and what it was sent."""
    if provider == 'chatgpt':
        return chat(*plan_answers(*steps), calls=calls), calls
    FakeClaude.outcome = [message('{') if step is BROKEN else message() if step is END else claude_message(tool_use(step[0], **step[1])) for step in steps]
    return chat(calls=calls), FakeClaude.requests


def turn(provider, offered, *steps, **sink):
    """A turn through the runner and the real request builder and parser. `sink`: the fake tools' settings."""
    made, sent = answers(provider, *steps, calls=[])
    asked = context(provider=provider, actions=offered)
    made.force_provider = provider

    async def chat_once(text, asked):
        result = await made.respond(text, asked)
        if result.status != 'completed':
            raise fri_runner.commands.UserFeedbackCheckFailure(result.error)
        return result

    async def whole():
        actions = Actions(**{'answers': [], **sink})
        first = await chat_once('hello', asked)
        return actions, await fri_runner.run(SimpleNamespace(chat_once=chat_once), actions, 'hello', asked, first)
    actions, (result, receipts, _) = asyncio.run(whole())
    return SimpleNamespace(ran=[a['kind'] for a in actions.ran], result=result, receipts=receipts, sent=sent)


def text_of(request):
    """The turn's own user message, whichever provider it was laid out for."""
    rows = request.get('input') or request['messages']
    user = [row['content'] for row in rows if row.get('role') == 'user' and isinstance(row['content'], str)]
    return json.loads(user[-1])


def result_of(request):
    """What the last tool result says."""
    if 'input' in request:
        return json.loads(request['input'][-1]['output'])
    return json.loads(request['messages'][-1]['content'][0]['content'][0]['text'])


both = pytest.mark.parametrize('provider', ['chatgpt', 'claude'])


@both
def test_only_a_description_the_tool_list_lacks_is_said_again(claude, provider):  # noqa: F811
    offered = {name: {'description': spec.description, 'channels': ['general']} for name, spec in TOOLS.items()}
    offered['web_search'] = {'description': TOOLS['web_search'].description + ' '}  # One byte more.
    offered['clarify'] = {'description': 'only for this turn', 'goals': ['play']}
    made, sent = answers(provider, END, calls=[])
    asyncio.run(made.respond('hello', context(provider=provider, actions=offered)))
    shown = text_of(sent[0])['available_actions']
    assert list(shown) == list(offered) and {tool['name'] for tool in sent[0]['tools']} == set(shown)
    assert shown['web_search'] == offered['web_search'] and shown['clarify'] == offered['clarify']
    assert all(shown[name] == {'channels': ['general']} for name in TOOLS if name not in ('web_search', 'clarify'))
    assert offered['read_recent']['description']  # The turn's own offer keeps it.


@both
@pytest.mark.parametrize('first', [READ, SEARCH], ids=['private read', 'archive search'])
def test_the_tool_list_and_first_message_stay_when_tools_are_withdrawn(claude, provider, first):  # noqa: F811
    done = turn(provider, everything(), first, END, answers=[{'messages': []}], private=('read_recent',))
    one, two = done.sent
    assert one['tools'] == two['tools'] and one['tool_choice'] == two['tool_choice']
    rows = 'input' if provider == 'chatgpt' else 'messages'
    assert two[rows][:len(one[rows])] == one[rows]
    left = result_of(two)['available_actions']
    assert left and not set(left) & set(WITHDRAWN) and set(left) < {tool['name'] for tool in two['tools']}


@both
@pytest.mark.parametrize('kind', WITHDRAWN)
def test_a_withdrawn_tool_is_refused_as_a_step_the_model_answers_from(claude, provider, kind):  # noqa: F811
    done = turn(provider, everything(), READ, (kind, {'anything': SECRET}), END, answers=[{'messages': []}], private=('read_recent',))
    assert done.ran == ['read_recent'] and done.result.reply == 'eh, works'
    assert [(r['kind'], r['outcome']) for r in done.receipts] == [('read_recent', 'completed'), (kind, 'rejected')]
    told = result_of(done.sent[2])
    assert told['receipt']['blocked'] == fri_runner.UNAVAILABLE and kind not in told['available_actions'] and told['available_actions']
    # What it was called with was never checked, so it goes nowhere.
    assert SECRET not in json.dumps([done.sent[2], done.receipts]) + fallback(done.receipts)


@both
def test_after_an_archive_search_a_command_is_refused_and_a_read_still_runs(claude, provider):  # noqa: F811
    done = turn(provider, everything(), SEARCH, ('gene_command', {'action': 'skip', 'argument': ''}), ('list_tasks', {'include_recent': False}), END,
                answers=[{'messages': []}, {'items': []}])
    assert done.ran == ['history_search', 'list_tasks'] and done.result.reply == 'eh, works'
    assert [r['outcome'] for r in done.receipts] == ['completed', 'rejected', 'completed']


@both
@pytest.mark.parametrize('sink', [{'ambient': True}, {'invitation': SimpleNamespace(outside=True)}], ids=['unprompted', 'outside ping'])
def test_an_unprompted_reply_answers_after_a_withdrawn_tool_with_nothing_left_to_use(claude, provider, sink):  # noqa: F811
    done = turn(provider, everything(), READ, ('cancel_task', {'task_id': 'a'*32}), END, answers=[{'messages': []}], private=('read_recent',), **sink)
    assert done.ran == ['read_recent'] and done.result.reply == 'eh, works' and len(done.sent) == 3
    assert done.sent[2]['tool_choice'] in ('none', {'type': 'none'}) and done.sent[2]['tools'] == done.sent[0]['tools']


@both
def test_with_no_tool_left_the_request_says_so_and_a_call_runs_nothing(claude, provider):  # noqa: F811
    done = turn(provider, everything(), ('run_learning', {'channel_id': ''}), READ, answers=[{'done': True}])
    assert done.sent[1]['tool_choice'] in ('none', {'type': 'none'}) and result_of(done.sent[1])['available_actions'] == {}
    assert done.ran == ['run_learning'] and done.result.reply == fallback(done.receipts) and len(done.receipts) == 1


@both
def test_a_tool_the_turn_never_had_is_still_an_unreadable_answer(claude, provider):  # noqa: F811
    made, _ = answers(provider, READ, calls=[])
    made.force_provider = provider
    result = asyncio.run(made.respond('hello', context(provider=provider, actions={'list_tasks': {}})))
    assert (result.status, result.action) == ('invalid_output', None)
    done = turn(provider, {'list_tasks': {}}, ('list_tasks', {'include_recent': False}), READ, answers=[{'items': []}])
    assert done.ran == ['list_tasks'] and done.result.reply == fallback(done.receipts) and len(done.receipts) == 1


@pytest.mark.parametrize('skip', [False, True], ids=['read', 'skip then read'])
def test_a_reminder_is_never_cancelled_after_a_private_read(tmp_path, monkeypatch, skip):
    """Through the real talk path and controller, where cancel_task itself has no check of its own for this."""
    async def scenario(env):
        item, calls = (await old_reminder(env))['id'], []
        ran, _ = red_side(env, {'output': 'Skipped'})
        read = ('read_recent', {'channel_id': str(CHANNEL), 'window': 'recent'})
        steps = [('gene_command', {'action': 'skip', 'argument': ''})]*skip + [read, ('cancel_task', {'task_id': item}), END]
        env.fri.chat = chat(*plan_answers(*steps), calls=calls)
        env.fri.chat.force_provider = 'chatgpt'
        assert (await talk(env)).reply == 'eh, works'
        assert await tasks(env) == [('dentist', 'scheduled')] and ran == [('skip', '')]*skip
        assert result_of(calls[-1])['receipt'] == {'blocked': fri_runner.UNAVAILABLE, 'kind': 'cancel_task', 'outcome': 'rejected'}
        assert all(call['tools'] == calls[0]['tools'] for call in calls)
    in_a_turn(tmp_path, monkeypatch, scenario, text='fri skip this and see what they said')


@pytest.mark.parametrize('kind, answer, saved_as', [
    ('read_recent', {'channel_id': '999', 'messages': []}, 'Earlier check: read_recent in channel 999. '),
    ('list_tasks', {'items': []}, None),
    ('web_sources', {'query': 'q', 'answer': 'a', 'checked_at': 'now', 'sources': ['https://real.example/']}, None)])
def test_a_withdrawn_last_step_never_stands_for_the_one_that_ran(tmp_path, monkeypatch, kind, answer, saved_as):
    async def execute(self, action):
        self.private_evidence = True  # What withdraws cancel_task.
        return dict(answer)
    monkeypatch.setattr('fri.fri_actions.Actions.execute', execute)
    monkeypatch.setattr('fri.fri_actions.Actions.available', AsyncMock(return_value={kind: {}, 'cancel_task': {}}))
    words = 'see [this](<https://real.example/>) and [that](<https://made-up.example/>)'

    async def scenario(env):
        arguments = {'read_recent': READ[1], 'list_tasks': {'include_recent': False}, 'web_sources': {'query': ''}}[kind]
        first, second = plan_answers((kind, arguments), ('cancel_task', {'task_id': 'a'*32}))
        env.fri.chat = chat(first, second, (200, completed({**REPLY, 'reply': words})))
        env.fri.chat.force_provider = 'chatgpt'
        result = await talk(env)
        assert ('made-up.example' in result.reply) is (kind != 'web_sources') and 'real.example' in result.reply
        await env.fri.record_turn(result)
        (stored,), _ = saved(env)
        assert stored.startswith(saved_as) if saved_as else stored == result.reply
    in_a_turn(tmp_path, monkeypatch, scenario, text='fri look at this')


@both
def test_a_web_answer_is_still_told_when_the_request_after_a_withdrawn_call_fails(claude, provider):  # noqa: F811
    found = {'query': 'q', 'answer': 'It is in March.', 'sources': ['https://a.example/'], 'checked_at': 'now'}
    sink = SimpleNamespace(answers=[{'messages': []}, found], private=('read_recent',))
    done = turn(provider, everything(), READ, ('web_search', {'query': 'q'}), ('cancel_task', {'task_id': 'a'*32}), BROKEN, **vars(sink))
    assert done.ran == ['read_recent', 'web_search'] and [r['outcome'] for r in done.receipts] == ['completed', 'completed', 'rejected']
    assert done.result.reply.startswith('lookup: It is in March.\ncancel: that step was rejected: ')
    assert last_run(done.receipts)['kind'] == 'web_search' and last_run(done.receipts[2:])['kind'] == 'cancel_task'
