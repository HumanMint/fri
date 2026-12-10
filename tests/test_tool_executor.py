"""I-4's executor and records around `fri_runner.run` (synthetic data only)."""

import asyncio
from dataclasses import dataclass, field
from unittest.mock import AsyncMock

import pytest

from fri import fri_runner
from fri.agent.tools.executor import Executor
from fri.fri_chat import ChatResult
from fri.fri_outcomes import Outcome, fallback


@pytest.mark.parametrize('action', [
    {'kind': 'work_save', 'work_id': '', 'version': True, 'title': 't', 'body': 'b', 'state': 'open'},
    {'kind': 'work_save', 'work_id': '', 'version': 1, 'title': 't', 'body': 'b'},
    {'kind': 'work_save', 'work_id': '', 'version': 1, 'title': 't', 'body': 'b', 'state': 'open', 'extra': 1},
    {'kind': 'read_recent', 'channel_id': '', 'window': 'invalid'},
])
def test_bad_arguments_are_rejected(action):
    from fri.agent.tools import TOOLS
    assert Executor().check(action, {action['kind']: {}}, TOOLS[action['kind']])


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
        self.contexts.append({**context, 'actions': dict(context['actions'])})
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


def test_an_unrequested_music_command_blocks_without_running():
    actions = Actions([], requested=False)
    fri = Fri(ChatResult(reply='ask again', status='completed'))
    result, receipts, _ = loop(actions, fri, act('gene_command', action='play', argument='x'), {'gene_command': {}})
    assert not actions.ran and receipts[0]['outcome'] == 'rejected' and result.reply == 'ask again'


def test_timed_out_write_has_uncertain_receipt():
    actions = Actions([])
    actions.execute = AsyncMock(side_effect=TimeoutError)
    _, receipts, _ = loop(actions, Fri(), act('work_save', **SAVE), {'work_save': {}})
    assert receipts[0]['outcome'] == Outcome.UNCERTAIN
