import asyncio

from compat_tests.sass_helpers import Scripted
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


def test_eval_turns_use_only_production_response_kinds():
    from fri.state.fri_responses import KINDS
    turns = [turn for case in model_text_cases()+sass_cases() for turn in case.get('turns', [])]
    assert turns and all(turn.get('response_kind', 'reply') in KINDS for turn in turns)
