"""I-4's executor and records around `fri_runner.run` (synthetic data only)."""

import asyncio
import json
from dataclasses import dataclass, field
from unittest.mock import AsyncMock

import pytest

from fri import fri_runner
from fri.agent.tools.executor import Executor, bind, confirm, turn_audience
from fri.agent.tools.records import ToolCall, ToolResult, Transcript, rendered
from fri.fri_chat import ChatResult
from fri.fri_outcomes import Outcome, fallback
from fri.fri_outcomes import receipt as tool_receipt
from fri.kernel import policy
from fri.kernel.audience import Audience
from fri.kernel.evidence import Fixed, synthetic
from fri.kernel.ids import UserId

ME = Audience.own(UserId('101'))


@dataclass(frozen=True)
class Spec:
    args: dict
    effect: str = 'send'


SAY = Spec({'text': {'type': 'string'}, 'page': {'type': 'integer'},
            'channel_id': {'type': 'string', 'ref': 'channel'}, 'message_id': {'type': 'string', 'ref': 'message'}})
OFFER = {'say': {'channels': [{'channel_id': '55', 'name': 'general'}], 'default_channel_id': '55'}}
GOOD = {'text': 'hi', 'page': 1, 'channel_id': '55', 'message_id': '900'}


def call(name='say', **args):
    return ToolCall('t:1', 't', Fixed(1), name, args or GOOD, 'model')


def ok(executor, **args):
    return executor.check(call(**args), OFFER, frozenset({'900'}), SAY)


def test_a_valid_call_is_claimed_and_the_same_effect_again_is_refused():
    executor = Executor('t')
    assert ok(executor) is None
    again = ok(executor)
    assert again.outcome == Outcome.REJECTED and again.effect_id == executor.effect_id(call())


@pytest.mark.parametrize('args', [
    {**GOOD, 'extra': 'x'}, {k: v for k, v in GOOD.items() if k != 'page'},
    {**GOOD, 'page': '1'}, {**GOOD, 'page': True}, {**GOOD, 'text': 7},
    {**GOOD, 'channel_id': '56'}, {**GOOD, 'message_id': '901'}], ids=[
    'extra', 'missing', 'str-for-int', 'bool-for-int', 'int-for-str', 'channel-not-offered', 'message-not-read'])
def test_bad_arguments_are_rejected(args):
    result = ok(Executor('t'), **args)
    assert result.outcome == Outcome.REJECTED and result.notice.text == result.evidence['blocked']


def test_unoffered_name_is_rejected():
    result = Executor('t').check(call('other'), OFFER, frozenset(), SAY)
    assert result.outcome == Outcome.REJECTED


def test_reserved_kind_cannot_claim_another_tools_fingerprint():
    executor = Executor('t')
    offers = {'first': {}, 'second': {}}
    first = call('first', kind='second', query='q')
    second = call('second', query='q')
    refusal = executor.check(first, offers, frozenset())
    assert refusal.outcome == Outcome.REJECTED
    assert not executor.outcomes
    assert executor.check(second, offers, frozenset()) is None


def test_a_retry_after_uncertain_is_rejected():
    executor, first = Executor('t'), call()
    assert executor.check(first, OFFER, frozenset({'900'}), SAY) is None
    executor.record(first, ToolResult('t:1', Outcome.UNCERTAIN, {}, None, executor.effect_id(first), None, None))
    assert ok(executor).outcome == Outcome.REJECTED


def test_the_effect_id_ignores_the_provenance_wrapper_and_the_step():
    executor = Executor('t')
    wrapped = ToolCall('t:2', 't', Fixed(2), 'say', {k: synthetic(v, ME) for k, v in GOOD.items()}, 'other')
    assert executor.effect_id(wrapped) == executor.effect_id(call())
    assert executor.effect_id(wrapped) == policy.effect_id('t', 'say', GOOD)
    assert Executor('u').effect_id(call()) != executor.effect_id(call())


def test_a_prepared_payload_confirms_only_unchanged_and_only_for_the_member_asked():
    audience = turn_audience(False, '77', 101)
    payload = {'changes': {'voice_notes': 'dry'}, 'version': 3}
    confirmation = bind('preview_voice', audience, payload, UserId('101'))
    confirm(confirmation, UserId('101'), 'preview_voice', audience, payload)
    with pytest.raises(policy.Refused):
        confirm(confirmation, UserId('101'), 'preview_voice', audience, {**payload, 'version': 4})
    with pytest.raises(policy.Refused):
        confirm(confirmation, UserId('102'), 'preview_voice', audience, payload)
    with pytest.raises(policy.Refused):
        confirm(confirmation, UserId('101'), 'preview_voice', turn_audience(True, '77', 101), payload)


def test_rendering_a_transcript_gives_the_receipts_the_prompt_always_read():
    first, second = tool_receipt('read_recent', {'messages': []}), tool_receipt('web_search', {'answer': 'a'})
    steps = tuple((call(), ToolResult('t:1', Outcome(r['outcome']), r, None, None, None, None)) for r in (first, second))
    context = rendered({'actions': {}, 'transcript': Transcript(steps)})
    expected = {'actions': {}, 'action_result': second, 'action_results': [first, second]}
    assert context == expected and json.dumps(context) == json.dumps(expected)
    assert rendered({'x': 1}) == {'x': 1}


# The loop itself, with fakes for Fri and the tool sink.
@dataclass
class Actions:
    answers: list
    public: bool = False
    channel: str = '77'
    user: int = 101
    ran: list = field(default_factory=list)
    requested: bool = True

    def command_requested(self, action):
        return self.requested

    async def execute(self, action):
        self.ran.append(action)
        return self.answers.pop(0)


class Fri:
    def __init__(self, *results):
        self.results, self.contexts = list(results), []

    async def chat_once(self, text, context):
        self.contexts.append(rendered({**context, 'actions': dict(context['actions'])}))
        return self.results.pop(0)


SAVE = dict(work_id='', version=1, title='t', body='b', state='open')


def act(kind, **fields):
    return ChatResult(action={'kind': kind, **fields}, status='completed')


def loop(actions, fri, first, offered):
    return asyncio.run(fri_runner.run(fri, actions, 'hello', {'actions': offered, 'model': 'm'}, first))


def test_the_loop_keeps_its_offers_and_hands_the_prompt_the_same_receipts():
    offered = {'read_recent': {'channels': []}, 'web_search': {'description': 'd'}}
    actions = Actions([{'messages': ['x']}, {'query': 'q', 'answer': 'a', 'sources': ['s'], 'checked_at': 'now'}])
    fri = Fri(act('web_search', query='q'), ChatResult(reply='done', status='completed'))
    result, receipts, research = loop(actions, fri, act('read_recent', channel_id='', window='recent'), offered)
    assert result.reply == 'done' and research['query'] == 'q' and len(receipts) == 2
    assert list(fri.contexts[0]['actions']) == ['web_search']
    assert list(fri.contexts[1]['actions']) == ['web_refine']
    assert fri.contexts[1]['action_results'] == receipts and fri.contexts[1]['action_result'] is receipts[-1]


def test_a_repeated_effect_never_runs_twice():
    actions = Actions([{'version': 2}])
    fri = Fri(act('work_save', **SAVE))
    result, receipts, _ = loop(actions, fri, act('work_save', **SAVE), {'work_save': {}})
    assert len(actions.ran) == 1 and result.reply == fallback(receipts)
    with pytest.raises(Exception, match='unavailable or already ran'):  # Nothing before it: the member's feedback.
        loop(Actions([]), Fri(), act('nope'), {'work_save': {}})


def test_an_unrequested_music_command_blocks_without_running(monkeypatch):
    executor = Executor('t')
    monkeypatch.setattr(fri_runner, 'Executor', lambda _: executor)
    actions = Actions([], requested=False)
    fri = Fri(ChatResult(reply='ask again', status='completed'))
    result, receipts, _ = loop(actions, fri, act('gene_command', action='play', argument='x'), {'gene_command': {}})
    assert not actions.ran and receipts[0]['outcome'] == 'rejected' and result.reply == 'ask again'
    assert list(executor.outcomes.values()) == [Outcome.REJECTED]


def test_timed_out_write_keeps_the_claimed_effect_id(monkeypatch):
    executor = Executor('t')
    monkeypatch.setattr(fri_runner, 'Executor', lambda _: executor)
    actions = Actions([])
    actions.execute = AsyncMock(side_effect=TimeoutError)
    steps = []
    make_result = fri_runner.ToolResult

    def capture(*args):
        result = make_result(*args)
        steps.append(result)
        return result

    monkeypatch.setattr(fri_runner, 'ToolResult', capture)
    _, receipts, _ = loop(actions, Fri(), act('work_save', **SAVE), {'work_save': {}})
    assert receipts[0]['outcome'] == Outcome.UNCERTAIN
    assert executor.outcomes == {steps[0].effect_id: Outcome.UNCERTAIN}


def test_read_result_carries_the_ledger_effect_id(monkeypatch):
    executor = Executor('t')
    monkeypatch.setattr(fri_runner, 'Executor', lambda _: executor)
    actions = Actions([{'messages': []}])
    fri = Fri()
    steps = []

    async def follow_up(_text, context):
        steps.extend(context['transcript'].steps)
        return ChatResult(reply='done', status='completed')

    fri.chat_once = follow_up
    loop(actions, fri, act('read_recent', channel_id='', window='recent'), {'read_recent': {}})
    [(call, result)] = steps
    assert result.effect_id == executor.effect_id(call)
    assert executor.outcomes == {result.effect_id: Outcome.COMPLETED}


def test_a_prepared_voice_preview_carries_its_bound_confirmation():
    preview = {'changes': {'voice_notes': 'dry'}, 'version': 1}
    actions = Actions([{'kind': 'preview_voice', 'settings_preview': preview}])
    steps = []
    asyncio.run(fri_runner._run(Fri(), actions, 'hi', {'actions': {'preview_voice': {}}, 'model': 'm'},
                                act('preview_voice', voice_notes='dry'),
                                {'steps': steps, 'research': None, 'active': None}))
    confirmation = steps[0][1].receipt
    audience = turn_audience(False, '77', 101)
    confirm(confirmation, UserId('101'), 'preview_voice', audience, preview)
    with pytest.raises(policy.Refused):
        confirm(confirmation, UserId('101'), 'preview_voice', audience, {**preview, 'version': 2})
