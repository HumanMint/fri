"""The ToolSpec registry: its contract, the schemas it generates, and a new tool plugging in without touching the loop."""

import asyncio
import dataclasses
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import discord
import pytest

from fri import fri_chat, fri_runner
from fri.agent import tools
from fri.agent.tools import TOOLS, ToolSpec, register
from fri.agent.tools.executor import Executor
from fri.agent.tools.schema import claude_tools, openai_tools, strict_fits, validate_args, within
from fri.fri_actions import Actions
from fri.fri_chat import ChatResult
from fri.gene_controls import own_words
from fri.persona.core import HASHES, VOICE

ORDER = ['read_recent', 'history_search', 'preview_voice', 'learning_overview', 'run_learning', 'web_search',
         'image_search', 'web_sources', 'gene_diagnose', 'gene_command', 'work_list', 'work_read', 'work_save',
         'channel_capabilities', 'prepare_post', 'schedule_task', 'list_tasks', 'cancel_task',
         'plan_prepare', 'clarify', 'web_refine', 'search_memory', 'remember', 'forget']
STRING = {'type': 'string'}


@pytest.fixture
def registry():
    before = dict(TOOLS)
    yield
    TOOLS.clear()
    TOOLS.update(before)


def spec(name, parameters=None, **fields):
    async def offer(actions, offering):
        return {'description': name}

    async def execute(actions, action):
        return {'kind': name, 'done': True}
    return ToolSpec(name, f'{name}.', parameters if parameters is not None else {'task_id': STRING}, offer, execute, **fields)


def test_the_contract_is_these_fields_in_registration_order():
    assert [field.name for field in dataclasses.fields(ToolSpec)] == [
        'name', 'description', 'parameters', 'offer', 'execute', 'required', 'validate', 'terminal',
        'persistent_write', 'read_only_after_history', 'revoked_after_private_read', 'prose_fields', 'outside_allowed']
    assert list(TOOLS) == ORDER and tools.registry.TOOLS is TOOLS and tools.registry.register is register
    assert not hasattr(tools, 'legacy')
    assert spec('x').required_fields == ('task_id',) and spec('x', required=()).required_fields == ()


def test_a_tool_registers_once(registry):
    register(spec('once'))
    with pytest.raises(ValueError, match='already registered'):
        register(spec('once'))
    assert list(TOOLS)[-1] == 'once'


def test_claude_tools_are_never_strict_and_follow_registration_order():
    listed = claude_tools(['web_search', 'read_recent', 'image_search'])
    assert [tool['name'] for tool in listed] == ['read_recent', 'web_search', 'image_search']
    assert 'strict' not in json.dumps(listed) and 'maxLength' not in json.dumps(listed)
    assert listed[0]['input_schema']['required'] == ['channel_id', 'window']
    assert listed[0]['description'] == TOOLS['read_recent'].description


def test_openai_tools_are_strict_only_where_the_tool_allows(registry):
    register(spec('maybe', {'task_id': STRING, 'when': STRING}, required=('task_id',)))
    register(spec('bounded', {'task_id': {'type': 'string', 'maxLength': 5}}))
    strict = {tool['name']: tool['strict'] for tool in openai_tools(['read_recent', 'maybe', 'bounded'])}
    assert strict == {'read_recent': True, 'maybe': False, 'bounded': False}


@pytest.mark.parametrize('args', [
    {'channel_id': '5'}, {'channel_id': '5', 'window': 'old'}, {'channel_id': 5, 'window': 'pins'},
    {'channel_id': '5', 'window': 'pins', 'extra': 1}, {'channel_id': 'x'*26, 'window': 'pins'}, 'pins', None])
def test_a_call_carries_exactly_its_parameters_checked(args):
    with pytest.raises(ValueError):
        validate_args(TOOLS['read_recent'], args, {})


def test_the_checks_a_schema_names_hold_for_every_type():
    save = TOOLS['work_save']
    ok = {'work_id': '', 'version': 1, 'title': 't', 'body': 'b', 'state': 'open'}
    assert validate_args(save, ok, {}) == ok
    for bad in ({**ok, 'version': True}, {**ok, 'version': 1000000}, {**ok, 'state': 'x'}, {**ok, 'body': 'b'*4001},
                {**ok, 'work_id': 'XYZ'}):
        with pytest.raises(ValueError):
            validate_args(save, bad, {})
    with pytest.raises(ValueError):
        validate_args(spec('typed', {'n': {'type': 'integer', 'minimum': 1, 'maximum': 3}, 's': {'type': 'string',
                      'minLength': 2, 'pattern': '^a'}}), {'n': 4, 's': 'ab'}, {})


# What a later area does: three tools, only register() and their own bodies, nothing in fri_chat or fri_runner.
def three_tools():
    register(spec('later_task', {'body': STRING, 'when': STRING, 'repeat': {'type': 'string', 'enum': ['daily', 'weekly']}},
                  required=('body', 'when'), persistent_write=True, revoked_after_private_read=True, terminal=True))
    register(spec('list_later', read_only_after_history=True))
    register(spec('cancel_later', revoked_after_private_read=True))


def test_a_new_tool_reaches_both_providers_and_the_checks_by_registering(registry):
    three_tools()
    assert list(TOOLS)[-3:] == ['later_task', 'list_later', 'cancel_later']
    claude = claude_tools(['later_task'])[0]['input_schema']
    assert claude['required'] == ['body', 'when'] and set(claude['properties']) == {'body', 'when', 'repeat'}
    assert {tool['name']: tool['strict'] for tool in openai_tools(['later_task', 'list_later'])} == {
        'later_task': False, 'list_later': True}
    schedule = TOOLS['later_task']
    assert validate_args(schedule, {'body': 'b', 'when': 'w'}, {}) == {'body': 'b', 'when': 'w'}
    for bad in ({'body': 'b'}, {'body': 'b', 'when': 'w', 'repeat': 'hourly'}, {'body': 'b', 'when': 'w', 'x': 1}):
        with pytest.raises(ValueError):
            validate_args(schedule, bad, {})
    action = {'kind': 'later_task', 'body': 'b', 'when': 'w'}
    executor = Executor()
    assert not executor.check(action, {'later_task': {}}, schedule) and executor.check(action, {'later_task': {}}, schedule)
    assert Executor().check({**action, 'repeat': 'hourly'}, {'later_task': {}}, schedule)
    parsed = fri_chat.parse_tool_call(ChatResult(), 'later_task', json.dumps({'body': 'b', 'when': 'w'}), 'c1',
                                      {'actions': {'later_task': {}}})
    assert (parsed.status, parsed.action, parsed.tool_call_id) == ('completed', action, 'c1')


class Fri:
    def __init__(self, *results):
        self.results, self.contexts = list(results), []

    async def chat_once(self, text, context):
        self.contexts.append(context)
        return self.results.pop(0)


class Sink:
    def __init__(self, private):
        self.private_evidence, self.ran = private, []

    async def execute(self, action):
        self.ran.append(action['kind'])
        return {'kind': action['kind'], 'done': True}


def loop(sink, fri, first, offered):
    return asyncio.run(fri_runner.run(fri, sink, 'hello', {'actions': offered, 'model': 'm'}, first))


def call(kind, call_id, **args):
    return ChatResult(action={'kind': kind, **args}, tool_call_id=call_id, status='completed')


def test_the_runner_reads_a_new_tools_policy_flags(registry):
    three_tools()
    offered = dict.fromkeys(['later_task', 'list_later', 'cancel_later', 'read_recent'], {})
    fri = Fri(ChatResult(reply='done', status='completed'))
    loop(Sink(False), fri, call('later_task', 'c1', body='b', when='w'), offered)
    assert fri.contexts[0]['actions'] == {} and fri.contexts[0]['initial_tools'] == tuple(offered)  # Terminal.
    assert [step['name'] for step in fri.contexts[0]['tool_trace']] == ['later_task']
    fri = Fri(ChatResult(reply='done', status='completed'))
    loop(Sink(True), fri, call('list_later', 'c2', task_id=''), offered)  # After private evidence: no revoked tool.
    assert set(fri.contexts[0]['actions']) == {'read_recent'}
    fri = Fri(ChatResult(reply='done', status='completed'))
    loop(Sink(False), fri, call('list_later', 'c3', task_id=''), offered)
    assert set(fri.contexts[0]['actions']) == {'later_task', 'cancel_later', 'read_recent'}


def test_the_task_tools_are_registered_as_area_two_locked_them():
    schedule, listing, cancel = TOOLS['schedule_task'], TOOLS['list_tasks'], TOOLS['cancel_task']
    assert (schedule.persistent_write, schedule.revoked_after_private_read, schedule.terminal) == (True, True, True)
    assert (listing.read_only_after_history, listing.terminal, listing.required_fields) == (True, False, ())
    assert (cancel.revoked_after_private_read, cancel.terminal, cancel.persistent_write) == (True, True, False)
    # "kind" is the action's own key (the tool's name), so the task's kind travels as task_kind.
    assert 'kind' not in schedule.parameters and schedule.parameters['task_kind']['enum'] == ['remind', 'agent_task', 'checkin']
    assert claude_tools(['schedule_task'])[0]['input_schema']['required'] == ['task_kind', 'body', 'local_time', 'timezone']
    assert claude_tools(['list_tasks'])[0]['input_schema']['required'] == []
    ok = {'task_kind': 'remind', 'body': 'b', 'local_time': '2030-01-01T09:00', 'timezone': 'UTC'}
    assert validate_args(schedule, ok, {}) == ok
    for bad in ({**ok, 'task_kind': 'daily'}, {**ok, 'body': 'b'*601}, {'kind': 'remind', **ok}):
        with pytest.raises(ValueError):
            validate_args(schedule, bad, {})
    assert validate_args(cancel, {'task_id': 'a'*32}, {}) == {'task_id': 'a'*32}
    for bad in ({'task_id': 'A'*32}, {'task_id': '../x'}, {'task_id': 'a'*31}):
        with pytest.raises(ValueError):
            validate_args(cancel, bad, {})
    assert validate_args(listing, {}, {}) == {} and validate_args(listing, {'include_recent': True}, {})


def test_voice_stays_byte_for_byte():
    import hashlib
    assert hashlib.sha256(VOICE.encode()).hexdigest() == HASHES['VOICE'] == (
        '81f74154d672b7dac26cb059a5f065640a3c59a89b8119fc7511fb4982a639c9')


def test_dm_history_read_back_stays_off_by_default(monkeypatch):
    from fri.fri_history_search import HistorySearch
    dm = Mock(spec=discord.Message)
    dm.channel, dm.guild, dm.webhook_id, dm.content = Mock(spec=discord.DMChannel, id=7), None, None, 'hi'
    dm.author = SimpleNamespace(id=3, bot=False)
    search = HistorySearch(SimpleNamespace(event=dm, public=False, invitation=None, channel=7, user=3, message='hi'))
    monkeypatch.delenv('FRI_DM_HISTORY_SEARCH', raising=False)
    assert not search.dm_candidate()
    monkeypatch.setenv('FRI_DM_HISTORY_SEARCH', '1')
    assert search.dm_candidate()  # Only the switch was off: every ownership and channel check is still there.
    search.actions.user = 4
    assert not search.dm_candidate()


def control_actions(argument_message, private):
    event = Mock(spec=discord.Message)
    event.id, event.content = 9, argument_message
    event.channel.fetch_message = AsyncMock(return_value=SimpleNamespace(author=SimpleNamespace(id=2), webhook_id=None,
                                                                         content='changed'))
    actions = Actions.__new__(Actions)
    actions.__dict__.update(guild=1, fri=SimpleNamespace(guild_id=1, user=None), event=event, message=argument_message,
                            user=3, pending=None, conversation={}, scope={}, revision=0, private_evidence=private,
                            derived=lambda: private, burst_permission=lambda action: None)
    return actions


@pytest.mark.parametrize('argument,blocked', [('Sad Machine', False), ('Another Members Song', True)])
def test_a_song_named_in_the_members_own_words_may_be_played_after_a_pin_read(argument, blocked, monkeypatch):
    monkeypatch.setattr('fri.fri_actions.discord_source', lambda event: Mock(model_dump=lambda: {}))
    message = 'fri play Sad Machine from the pinned post'
    assert own_words(argument, message) is (not blocked)
    result = asyncio.run(control_actions(message, True).control({'action': 'play', 'argument': argument}, {}))
    assert result['blocked'].startswith('Name the song' if blocked else 'The original request changed')


def test_a_reply_keeps_only_links_the_lookup_verified():
    from fri.fri_web import cite_reply
    receipt = {'sources': ['https://example.com/a']}
    reply = 'see [the post](<https://example.com/a>), not [that](<https://evil.example/b>) or https://evil.example/c [source 1](<https://example.com/a>)'
    kept = cite_reply(reply, receipt)
    assert '[the post](<https://example.com/a>)' in kept and 'evil.example' not in kept and 'source 1' not in kept
    assert 'example.com' not in cite_reply(reply, receipt, allow_inline_links=False)  # An image search shows no links.
    assert 'example.com/a' in cite_reply('ok', receipt, include_sources=True)


def test_within_skips_arguments_the_call_left_out_or_nulled():
    check = within(timezone=40, context_note=10, count=(1, 5))
    check({}, {})
    check({'timezone': None, 'context_note': None, 'count': None}, {})
    check({'timezone': 'UTC', 'context_note': 'short', 'count': 4}, {})
    with pytest.raises(ValueError):
        check({'context_note': 'x'*11}, {})


def test_strict_mode_only_for_tools_it_can_express_at_every_depth():
    nested = {'a': {'type': 'object', 'properties': {'b': {'type': 'string', 'maxLength': 3}}}}
    closed = {'a': {'type': 'object', 'properties': {'b': STRING}, 'additionalProperties': False}}
    assert strict_fits(closed) and not strict_fits(nested)
    assert not strict_fits({'a': {'type': 'object', 'properties': {'b': STRING}}})


def test_a_name_the_registry_lacks_never_makes_an_empty_tool_list():
    assert fri_chat.tool_names({'actions': {'ghost': {}}}) == (set(), None)
    assert fri_chat.tool_names({'actions': {}, 'initial_tools': ('ghost',), 'tool_trace': [{'name': 'ghost'}]}) == (set(), None)
    assert fri_chat.tool_names({'actions': {'web_search': {}, 'ghost': {}}}) == ({'web_search'}, 'auto')
