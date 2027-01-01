"""Fri's own code breaks: what it counts, what it files, what a member's report of it leads to, and what the owner reads."""

import asyncio
import json
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import discord
import httpx
import pytest

from compat_tests.fri_actions_helpers import harness
from compat_tests.shared_helpers import event
from compat_tests.test_fri_heartbeat import heartbeat  # noqa: F401
from compat_tests.test_fri_reviews import finished, said
from fri import fri_fixes_own
from fri.agent.tools import TOOLS
from fri.agent.tools.schema import openai_tools, validate_args
from fri.fri_actions import NOT_STARTED, Actions
from fri.fri_chat import ChatResult, Refused, invalid
from fri.fri_errors import ControllerRejected, ControllerUnavailable
from fri.fri_fixes_own import check, counted, note
from fri.fri_reviews import own_words, review_message
from fri.fri_times import render_tree

SECRET = 'ada told me the party is on friday'


def broken():
    render_tree({'x': Mock(side_effect=ValueError(SECRET))}, None)
    raise KeyError(SECRET)


def noted(times=1, exc=None, file='fri_times.py', kind='KeyError'):
    for _ in range(times):
        if exc:
            note(exc)
        else:
            fri_fixes_own.SEEN.setdefault((kind, file, 'render'), []).append(fri_fixes_own.time.time())


@pytest.fixture
def agent(tmp_path):
    answers = {}
    fri = SimpleNamespace(user=SimpleNamespace(id=77), owner_id=10, data=tmp_path, get_user=lambda _: fri.owner,
                          owner=SimpleNamespace(send=AsyncMock()),
                          api=AsyncMock(side_effect=lambda *_: answers.get('now', {'accepted': True, 'id': 'a'*12})))
    return SimpleNamespace(fri=fri, answers=answers)


def test_a_failed_stage_is_counted_by_type_and_place_and_nothing_else(heartbeat, caplog):  # noqa: F811
    caplog.set_level(logging.DEBUG)
    agent = heartbeat.agent

    async def reads():
        from fri.state.privacy import clean
        clean(SimpleNamespace(strip=lambda: exec('raise KeyError(said)', {'said': SECRET})))
    for _ in range(2):
        assert not asyncio.run(agent.stage('memes', reads))
    assert counted() == [{'type': 'KeyError', 'file': 'state/privacy.py', 'function': 'clean', 'count': 2}]
    assert SECRET not in caplog.text and SECRET not in repr(fri_fixes_own.SEEN) and SECRET not in json.dumps(agent.stages)


@pytest.mark.parametrize('error', [
    ControllerUnavailable('x'), ControllerRejected('x', 400), TimeoutError(), ConnectionResetError(), httpx.ReadTimeout('x'),
    discord.HTTPException(SimpleNamespace(status=500, reason='x'), 'x'), discord.ClientException('x')])
def test_someone_elses_trouble_is_not_counted(heartbeat, error):  # noqa: F811
    assert not asyncio.run(heartbeat.agent.stage('memes', AsyncMock(side_effect=error)))
    assert counted() == []


def test_a_reply_refused_without_raising_is_counted_too():
    invalid(ChatResult(), Refused('More than one tool call'))
    assert counted() == [{'type': 'garbled', 'file': 'fri_chat.py', 'function': 'invalid', 'count': 1}]


def test_only_the_last_day_counts(monkeypatch):
    noted(3)
    now = fri_fixes_own.time.time()
    monkeypatch.setattr(fri_fixes_own, 'time', SimpleNamespace(time=lambda: now+86401))
    assert counted() == []


def test_the_third_error_files_one_job_from_its_names_alone(agent):
    noted(2)
    asyncio.run(check(agent))
    agent.fri.api.assert_not_awaited()
    noted(1)
    for _ in range(3):
        asyncio.run(check(agent))
    agent.fri.api.assert_awaited_once_with('POST', '/repairs/own', {
        'user_id': '77', 'type': 'KeyError', 'file': 'fri_times.py', 'function': 'render', 'count': 3})
    agent.fri.owner.send.assert_not_awaited()


def test_one_refused_for_now_is_asked_again_and_never_becomes_a_request(agent):
    noted(3)
    agent.answers['now'] = {'accepted': False, 'reason': 'coding is off, so this goes to the owner.'}
    for _ in range(2):
        asyncio.run(check(agent))
    assert [call.args[1] for call in agent.fri.api.await_args_list] == ['/repairs/own']*2
    agent.fri.owner.send.assert_not_awaited()


def test_a_closed_file_is_told_to_the_owner_once_per_version_also_after_a_restart(agent):
    noted(3, file='fri_fix_judge.py')
    agent.answers['now'] = {'accepted': False, 'closed': True, 'live': 'e'*40}
    for _ in range(2):
        asyncio.run(check(agent))
        fri_fixes_own.SETTLED.clear()
    text, = agent.fri.owner.send.await_args.args
    assert agent.fri.owner.send.await_count == 1
    assert text.replace('\\', '') == (
        'i found something broken in me that i may not fix: KeyError in fri_fix_judge.py. a maintainer has to.')
    agent.answers['now'] = {**agent.answers['now'], 'live': 'f'*40}
    asyncio.run(check(agent))
    assert agent.fri.owner.send.await_count == 2


def test_a_lost_message_to_the_owner_is_tried_again(agent):
    noted(3, file='fri_usage.py')
    agent.answers['now'] = {'accepted': False, 'closed': True, 'live': ''}
    agent.fri.owner.send.side_effect = [discord.HTTPException(SimpleNamespace(status=500, reason='x'), 'x'), None]
    with pytest.raises(discord.HTTPException):
        asyncio.run(check(agent))
    asyncio.run(check(agent))
    assert agent.fri.owner.send.await_count == 2


def test_the_heartbeat_files_what_its_stages_ran_into(heartbeat):  # noqa: F811
    agent, filed = heartbeat.agent, []
    usual = heartbeat.fri.api.side_effect

    async def api(method, path, body=None):
        if path == '/repairs/own':
            filed.append(body)
            return {'accepted': True}
        return await usual(method, path, body)
    heartbeat.fri.api.side_effect, heartbeat.fri.user = api, SimpleNamespace(id=77)
    agent.check_memes = AsyncMock(side_effect=RuntimeError(SECRET))
    for _ in range(4):
        asyncio.run(agent.heartbeat.coro(agent))
    assert filed == [{'user_id': '77', 'type': 'RuntimeError', 'file': 'fri_agent.py', 'function': 'stage', 'count': 3}]


@pytest.mark.parametrize('where', ['itself', 'helper'])
def test_its_own_failures_are_logged_but_never_counted_or_filed(heartbeat, monkeypatch, caplog, where):  # noqa: F811
    agent, asked = heartbeat.agent, []
    usual = heartbeat.fri.api.side_effect

    async def api(method, path, body=None):
        if path == '/repairs/own':
            asked.append(body)
            return {} if where == 'itself' else {'accepted': False, 'closed': True, 'live': 'e'*40}  # No 'accepted': KeyError.
        return await usual(method, path, body)
    heartbeat.fri.api.side_effect, heartbeat.fri.user = api, SimpleNamespace(id=77)
    if where == 'helper':
        monkeypatch.setattr('fri.private_files.os.replace', Mock(side_effect=PermissionError(SECRET)))
    noted(3)
    for _ in range(5):
        asyncio.run(agent.heartbeat.coro(agent))
    error = 'KeyError' if where == 'itself' else 'PermissionError'
    assert agent.stages['own_errors']['error'] == error and agent.heartbeat_status == 'deferred'
    assert f'stage own_errors deferred: {error}' in caplog.text
    assert counted() == [{'type': 'KeyError', 'file': 'fri_times.py', 'function': 'render', 'count': 3}]
    assert len(asked) == 5 and {body['file'] for body in asked} == {'fri_times.py'}


def test_the_tool_asks_which_bot_and_stays_strict():
    [tool] = openai_tools(['gene_diagnose'])
    assert tool['strict'] and tool['parameters']['properties']['bot']['enum'] == ['gene', 'fri']
    spec = TOOLS['gene_diagnose']
    assert validate_args(spec, {'channel_id': '', 'bot': 'fri'}, {})
    for bad in ({'channel_id': ''}, {'channel_id': '', 'bot': 'both'}):
        with pytest.raises(ValueError):
            validate_args(spec, bad, {})


@pytest.mark.parametrize('outcome', ['accepted', 'refused', 'rejected', 'unknown', 'switched_off', 'quiet', 'no_answer', 'nothing_proposed'])
def test_a_member_says_fri_is_broken(monkeypatch, tmp_path, caplog, outcome):
    caplog.set_level(logging.DEBUG)
    report = 'fri forgot zebrafish-umbrella again, ask Ada Lovelace'

    async def scenario():
        fri, agent, _, _ = harness(monkeypatch, tmp_path)
        agent.state['auto_repairs_enabled'] = outcome != 'switched_off'
        agent.stages = {'memes': {'at': 1, 'last_ok': None, 'error': 'KeyError'}}
        noted(2)
        actions = Actions(agent, 20, 1, True)
        actions.event = event(user=20, channel=1, content=report)
        actions.event.webhook_id = None
        actions.event.channel.fetch_message = AsyncMock(return_value=actions.event)
        actions.message, actions.valid = report, AsyncMock(return_value=True)
        actions.scope = {'guild_id': '123', 'user_id': '20', 'channel_id': '1', 'conversation_id': 'public:1'}
        called = []

        async def api(method, path, body=None):
            called.append((path, body))
            if path == '/repairs':
                if outcome == 'rejected':
                    raise ControllerRejected('no')
                if outcome == 'unknown':
                    raise ControllerUnavailable('no answer')
                return {'accepted': outcome == 'accepted', 'id': 'a'*12, 'reason': 'so this goes to the owner.'}
            return {'/chat/context': {'revision': 0}, '/repairs/recent': {'repairs': []}}[path]
        fri.api = api
        gate = 'quiet' if outcome == 'quiet' else 'investigate'
        proposed = '' if outcome == 'nothing_proposed' else 'Keep what was said.'
        agent.run = AsyncMock(side_effect=[
            ({'action': gate, 'source_id': str(actions.event.id)}, {}, 'completed'),
            ({'summary': 'Recall loses a topic.', 'proposed_request': proposed}, {}, 'failed' if outcome == 'no_answer' else 'completed')])
        result = await actions.execute({'kind': 'gene_diagnose', 'channel_id': '', 'bot': 'fri'})
        await fri.close()
        return agent, called, result
    agent, called, result = asyncio.run(scenario())
    assert all(path in ('/chat/context', '/repairs/recent', '/repairs') for path, _ in called)  # Nothing of Gene's is read.
    assert all(body['bot'] == 'fri' for path, body in called if path.startswith('/repairs'))
    evidence = agent.run.await_args_list[0].args[2]
    assert evidence['health'] == {'stages': agent.stages, 'own_errors_today': counted()} and evidence['receipts'] == []
    asked = ' '.join(call.args[1] for call in agent.run.await_args_list)
    assert 'about Fri, this bot itself' in asked and ' Gene' not in asked and 'cogs/' not in asked
    if outcome != 'quiet':
        assert "The fix is in Fri's own code." in asked
    sent = [body for path, body in called if path == '/repairs']
    if outcome in ('accepted', 'refused', 'rejected', 'unknown'):
        assert sent[0]['body'] == 'Assessment: Recall loses a topic.\n\nProposed repair: Keep what was said.'
    else:
        assert not sent
    for private in ('zebrafish', 'Ada', 'Lovelace'):
        assert private not in json.dumps(sent and sent[0]['body']) and private not in caplog.text
    assert not result.get('proposed_request')  # So no preview of a request, which would be built on Gene.
    if outcome == 'accepted':
        assert result['repair']['accepted']
    elif outcome == 'unknown':
        assert result['repair']['uncertain']
    else:
        assert result['repair'] == NOT_STARTED == {'accepted': False, 'reason': 'Nothing started. A maintainer has to look at this.'}


def own_fix(**extra):
    item = finished('a reminder said the wrong hour. now it says the right one.', url='https://github.com/HumanMint/fri/pull/7', **extra)
    return {**item, 'bot': 'fri'}


@pytest.mark.parametrize('owner_only', [True, False])
def test_the_owner_is_asked_about_fris_own_fix_in_these_words(owner_only):
    async def scenario():
        embed, labels = said(own_fix(owner_only=owner_only, small=True))
        assert embed.to_dict() == {'type': 'rich', 'flags': 0, 'title': 'A fix for me, your call', 'color': 0x5865F2,
            'description': 'a reminder said the wrong hour. now it says the right one.\n'
                           '**tested:** a new test failed before the fix and passes now, all other tests pass, and a second '
                           'agent checked exactly this version.\nif you say yes, it goes out with my next update, which a '
                           'maintainer runs.'}
        assert labels == ['Yes, ship it', 'No', 'See the code']
    asyncio.run(scenario())


def test_the_code_button_opens_only_the_jobs_own_repository():
    async def scenario():
        for item in ({**own_fix(), 'bot': 'gene'}, {**finished(), 'bot': 'fri'}):
            assert said(item)[1] == ['Yes, ship it', 'No']
    asyncio.run(scenario())


def test_fris_changed_words_are_shown_before_and_after_and_escaped():
    async def scenario():
        embed, _ = said(own_fix(texts=[{'old': '**hey** @everyone', 'new': 'hi'}, {'old': 'a', 'new': 'b'}]))
        [field] = embed.fields
        assert field.name == 'my words, before and after'
        assert field.value == 'before: \\*\\*hey\\*\\* @\u200beveryone\nafter: hi\n\nbefore: a\nafter: b'
        assert not said({**own_fix(texts=[{'old': 'a', 'new': 'b'}]), 'bot': 'gene'})[0].fields
    asyncio.run(scenario())


def test_long_words_are_cut_to_what_discord_takes():
    for text in ('*'*400, '\\'*400, 'a'*400):
        value = own_words([{'old': text, 'new': text}]*5)
        assert len(value) <= 1024 and value.endswith(' …\nmore in the code')
        assert not value.removesuffix(' …\nmore in the code').endswith('\\')


def test_an_own_error_names_fri_as_the_one_who_noticed():
    async def scenario():
        item = own_fix()
        item['job'].update(source_id='own:x', user_id='77')
        embed, attachment, _ = review_message(item)
        assert [(field.name, field.value) for field in embed.fields] == [('Reported by', 'Fri · noticed it myself')]
        assert 'Reported by: Fri (noticed it myself)\n' in attachment.fp.read().decode()
    asyncio.run(scenario())
