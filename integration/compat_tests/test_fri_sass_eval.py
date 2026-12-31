import asyncio

from compat_tests.sass_helpers import Scripted
from fri.fri_chat import ChatResult
from fri.fri_eval import evaluate, model_text_cases, sass_cases


def scored(replies):
    async def run():
        return {case['name']: case['passed'] async for case, _ in
                evaluate(Scripted(replies), 'gpt-6.1-sol', 'high', suite='sass')}
    return asyncio.run(run())


def test_every_sass_case_is_scored_and_a_failed_call_fails(grader):
    assert all({'max_chars', 'expected_action'} & case.keys() for case in sass_cases())
    results = scored({})
    assert len(results) == len(sass_cases()) and not any(results.values()) and not grader[0]


def test_a_completed_reply_is_graded(grader):
    case = sass_cases()[0]
    results = scored({case['text']: 'sure.'})
    assert [data['fri_reply'] for data in grader[0]] == ['sure.'] and results[case['name']+':grade'] is True


def test_a_ping_after_a_failure_may_run_the_gene_check_or_say_it_cant_tell(grader):
    def passed(reply):
        case = next(case for case in sass_cases() if case['name'] == 'test_ping_after_failure')
        async def run():
            chat = Scripted({})

            async def respond(text, context):
                asked = context['turns'] == case['turns']
                assert not asked or list(context['actions']) == ['gene_diagnose']
                return reply if asked else ChatResult(status='failed')
            chat.respond = respond
            return {row['name']: row['passed'] async for row, _ in evaluate(chat, 'gpt-6.1-sol', 'high', suite='sass')}
        return asyncio.run(run())['test_ping_after_failure']
    assert passed(ChatResult(status='completed', action={'kind': 'gene_diagnose', 'channel_id': ''}))
    assert [data['fri_action']['kind'] for data in grader[0]] == ['gene_diagnose']
    assert passed(ChatResult(status='completed', reply="can't tell yet."))
    assert not passed(ChatResult(status='completed', action={'kind': 'gene_command', 'action': 'play', 'argument': ''}))
    assert not passed(ChatResult(status='completed', reply='lol it works'))
    assert not passed(ChatResult(status='failed', action={'kind': 'gene_diagnose', 'channel_id': ''}))


def test_eval_turns_use_only_production_response_kinds():
    from fri.state.fri_responses import KINDS
    turns = [turn for case in model_text_cases()+sass_cases() for turn in case.get('turns', [])]
    assert turns and all(turn.get('response_kind', 'reply') in KINDS for turn in turns)
