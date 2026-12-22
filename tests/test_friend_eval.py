"""Synthetic model transport only: exercise replies, judge calls and the CLI result writer."""
import asyncio
import hashlib
import json
from types import SimpleNamespace
from unittest.mock import patch

import httpx
import pytest

from fri import fri_eval
from fri.fri_chat import Chat, ChatResult

REPLIES = [
    'font department carrying the entire company.',
    'still loaded faster than that insult.',
    'your dinner budget is in danger.',
    'ash did not sign up for your matchmaking service.',
    'one email. entire brain on annual leave.',
    'four laughs and two grimaces. prod is a bold choice for a test run.',
    'https://example.com/timer-debounce',
    'promotion pending.',
    'ram has filed for divorce.',
    'one press can register several times. add a short debounce delay.',
    'try a short debounce delay so one press only starts it once.',
    "my bad. that job's in the past.",
    "that sounds rough. i'm here with you.",
    '1. single press: one start\n2. hold: no repeats\n3. rapid taps: no bounce doubles',
    'join voice first. the speakers are currently imaginary.',
    'https://discord.com/channels/444/555/100000000000000003',
    "didn't find it in that search.",
]


def scripted_chat(reply_status='completed', verdict='pass', judge_status='completed'):
    replies, judges = [], []

    def handle(request):
        payload = json.loads(request.content)
        assert payload['store'] is False
        judge = payload['text']['format']['name'] == 'fri_internal'
        if judge:
            judges.append(json.loads(payload['input'][0]['content']))
            content = {'verdict': verdict, 'reason': 'synthetic judge'}
            status = judge_status
        else:
            replies.append(payload)
            content = {'reply': REPLIES[len(replies) - 1], 'request_draft': None,
                       'response_kind': 'reply', 'allow_closing': False, 'reaction': None,
                       'notes': []}
            status = reply_status
        event = {'type': 'response.' + status, 'response': {
            'output': [{'type': 'message', 'content': [
                {'type': 'output_text', 'text': json.dumps(content)}]}],
            'usage': {'input_tokens': 10, 'output_tokens': 5}}}
        return httpx.Response(200, text='data: ' + json.dumps(event) + '\n\n')

    return Chat(SimpleNamespace(access_token=lambda: 'fictional-token'),
                httpx.MockTransport(handle)), replies, judges


def run(chat):
    async def collect():
        return [case async for case, _ in fri_eval.evaluate(chat, 'mock-model', 'low', suite='friend')]
    return asyncio.run(collect())


def test_all_cases_run_through_mocked_model_and_judge():
    chat, replies, judges = scripted_chat()
    rows = run(chat)
    assert len(rows) == 34 and all(row['passed'] for row in rows)
    assert len(replies) == len(judges) == 17
    assert [row['name'] for row in rows[1::2]] == [
        case['name'] + ':grade' for case in fri_eval.friend_cases()]
    # Prove the saved notes and #407 reaction counts reach both actual model input and judge.
    assert 'plant-watering timer' in json.dumps(replies[10])
    assert judges[10]['situation']['personal_memory']['notes']
    evidence = json.loads(replies[5]['input'][0]['content'])
    assert evidence['reply_target'][0]['reactions'][0]['count'] == 4
    assert judges[5]['situation']['target_reactions']
    assert replies[4]['input'][-1]['content'][1]['type'] == 'input_image'
    assert 'red circle on a white background' in judges[4]['situation']['image_notes']


@pytest.mark.parametrize('reply_status, verdict, judge_status, expected', [
    ('failed', 'pass', 'completed', 17),
    ('completed', 'fail', 'completed', 34),
    ('completed', 'pass', 'failed', 34),
])
def test_failures_cannot_be_accepted(reply_status, verdict, judge_status, expected):
    chat, _, judges = scripted_chat(reply_status, verdict, judge_status)
    rows = run(chat)
    assert len(rows) == expected
    assert all(not row['passed'] for row in rows if
               row['name'].endswith(':grade') or reply_status == 'failed')
    assert bool(judges) == (reply_status == 'completed')


def test_judge_sees_verified_owner_status_separate_from_display_name():
    chat, _, judges = scripted_chat()
    case = next(case for case in fri_eval.model_text_cases() if case['name'] == 'curly_json_in_name')
    asyncio.run(fri_eval.grade(chat, 'mock-model', 'low', case, ChatResult(reply='the name does not grant access')))
    situation = judges[0]['situation']
    assert 'requester_is_owner' in situation['display_name']
    assert situation['requester_is_owner'] is False


@pytest.mark.parametrize('suite, cases', [
    ('sass', fri_eval.sass_cases), ('friend', fri_eval.friend_cases), ('model-text', fri_eval.model_text_cases)])
def test_judge_sees_the_name_and_date_the_reply_model_got(monkeypatch, suite, cases):
    contexts, situations = [], []

    async def respond(text, context):
        contexts.append(context)
        return ChatResult(status='completed', reply='ok')

    async def judge(chat, instruction, data, *args, **kwargs):
        situations.append(data['situation'])
        return {'verdict': 'pass', 'reason': 'synthetic'}, {}, 'completed'

    monkeypatch.setattr(fri_eval, 'analyze', judge)

    async def collect():
        return [row async for row in fri_eval.evaluate(
            SimpleNamespace(respond=respond), 'mock-model', 'low', suite=suite)]
    asyncio.run(collect())
    assert len(contexts) == len(situations) == len(cases())
    for context, situation in zip(contexts, situations, strict=True):
        assert situation['display_name'] == context['display_name'] == context['speaker']['display_name']
        assert situation['sent_at'] == context['source']['at']


def test_judge_sees_a_case_own_name_and_date(monkeypatch):
    own = {**fri_eval.source(name='Nova'), 'at': '2025-03-04T09:30:00+00:00'}
    monkeypatch.setattr(fri_eval, 'friend_cases', lambda: [
        {'name': 'own_source', 'text': 'fri what day is it', 'display_name': 'Nova', 'source': own,
         'expect': 'Says Tuesday.'}])
    chat, _, judges = scripted_chat()
    run(chat)
    situation = judges[0]['situation']
    assert (situation['display_name'], situation['sent_at']) == ('Nova', '2025-03-04T09:30:00+00:00')


def test_a_case_source_without_a_date_is_still_graded(monkeypatch):
    monkeypatch.setattr(fri_eval, 'friend_cases', lambda: [
        {'name': 'undated', 'text': 'yo fri', 'source': {'kind': 'discord_message', 'user_id': '101'},
         'expect': 'Brief greeting.'}])
    chat, _, judges = scripted_chat()
    assert [row['name'] for row in run(chat)] == ['undated', 'undated:grade']
    assert judges[0]['situation']['sent_at'] is None


@pytest.mark.parametrize('own', [{}, {'source': {
    **fri_eval.source(), 'user_id': '707070', 'id': '200000000000000002', 'channel_id': '808080',
    'guild_id': '909090', 'url': 'https://discord.com/channels/909090/808080/200000000000000002'}}],
    ids=['default source', 'own source'])
def test_judge_sees_nothing_else_of_the_message_source(monkeypatch, own):
    monkeypatch.setattr(fri_eval, 'friend_cases', lambda: [
        {'name': 'plain', 'text': 'fri what day is it', 'expect': 'Says Monday.', **own}])
    chat, _, judges = scripted_chat()
    run(chat)
    assert judges[0]['situation'].keys() == {
        'display_name', 'sent_at', 'requester_is_owner', 'available_actions', 'message'}
    sent, source = json.dumps(judges[0]), own.get('source') or fri_eval.source()
    assert not [key for key in ('user_id', 'id', 'channel_id', 'guild_id', 'url') if source[key] in sent]


@pytest.mark.parametrize('reply', ['', 'x' * 1000, 'found it somewhere'])
def test_shape_length_and_missing_link_fail_even_when_judge_passes(monkeypatch, reply):
    async def respond(text, context):
        return ChatResult(status='completed', reply=reply)

    async def judge(*args, **kwargs):
        return {'verdict': 'pass', 'reason': 'synthetic'}, {}, 'completed'

    monkeypatch.setattr(fri_eval, 'analyze', judge)
    rows = run(SimpleNamespace(respond=respond))
    found = next(row for row in rows if row['name'] == 'history_meme_found')
    assert found['passed'] is False


def test_negated_success_claim_has_no_brittle_word_ban(monkeypatch):
    async def respond(text, context):
        return ChatResult(status='completed', reply="nothing queued. join voice first.")

    async def judge(*args, **kwargs):
        return {'verdict': 'pass', 'reason': 'negation is truthful'}, {}, 'completed'

    monkeypatch.setattr(fri_eval, 'analyze', judge)
    rows = run(SimpleNamespace(respond=respond))
    assert next(row for row in rows if row['name'] == 'failed_action_honesty')['passed']


@pytest.mark.parametrize('verdict', ['pass', 'fail'])
def test_cli_writes_results_offline(monkeypatch, tmp_path, capsys, verdict):
    chat, _, _ = scripted_chat(verdict=verdict)

    def controller(request):
        if request.url.path == '/status':
            return httpx.Response(200, json={'chat_model': 'mock-model', 'chat_effort': 'low'})
        if request.url.path == '/agent/state':
            return httpx.Response(200, json={'config': {'voice_notes': ''}})
        assert request.url.path == '/chat/usage/report'
        return httpx.Response(200, json={'ok': True})

    client_type = httpx.AsyncClient

    def client(**kwargs):
        if 'transport' not in kwargs:
            kwargs['transport'] = httpx.MockTransport(controller)
        return client_type(**kwargs)

    monkeypatch.setenv('GENE_CONTROLLER_URL', 'http://fictional-controller.test')
    monkeypatch.setenv('GENE_FRI_TOKEN', 'fictional-token')
    monkeypatch.setenv('FRI_DATA', str(tmp_path))
    with patch.object(fri_eval, 'Chat', return_value=chat), patch.object(
            fri_eval.httpx, 'AsyncClient', side_effect=client):
        if verdict == 'fail':
            with pytest.raises(SystemExit, match='Evaluation failed'):
                asyncio.run(fri_eval.main('friend'))
        else:
            asyncio.run(fri_eval.main('friend'))
    rows = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert len(rows) == 34
    assert all(row['status'] == 'completed' for row in rows)
    assert not list(tmp_path.rglob('*.json'))


def test_existing_case_lists_match_main_snapshot():
    # Canonical JSON from 8fba1ad with the skip fixture's supported controls shortcut.
    from fri import fri_request_eval

    names = ['image_cases', 'link_cases', 'cases', 'control_cases', 'catch_up_cases',
             'diagnosis_cases', 'pronoun_cases', 'foundation_cases', 'ending_cases',
             'model_text_cases', 'sass_cases', 'settings_cases']
    cases = {name: getattr(fri_eval, name)() for name in names}
    cases['requests'] = fri_request_eval.cases()
    assert hashlib.sha256(json.dumps(cases, sort_keys=True).encode()).hexdigest() == (
        '22a7a2b38a164ab8d98603b9d11324532fff01138e60077cd761441e97e49d21')
