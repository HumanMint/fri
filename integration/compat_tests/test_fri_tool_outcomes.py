import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import discord
import pytest

from compat_tests.fri_actions_helpers import harness
from compat_tests.shared_helpers import (
    control_body,  # noqa: F401
    event,
    headers,
)
from compat_tests.test_fri_social import DM, confirmed, source
from compat_tests.test_fri_social import api as social_api  # noqa: F401
from fri import feedback as commands
from fri.fri_chat import ChatResult
from fri.fri_errors import ControllerRejected
from fri.fri_memory import units
from fri.fri_outcomes import fallback, receipt, unrecorded
from fri.fri_runner import run
from fri.state.store import Store


@pytest.mark.parametrize('value,outcome', [
    ({'output': 'Track enqueued'}, 'completed'),
    ({'blocked': 'DJ permission required'}, 'rejected'),
    ({'error': 'Search unavailable'}, 'failed'),
    ({'uncertain': 'Gene restarted'}, 'uncertain'),
    ({'done': True}, 'uncertain'),
])
def test_outcomes_distinguish_known_refusal_failure_and_uncertainty(value, outcome):
    actual = receipt('gene_command', value)
    assert actual['outcome'] == outcome
    text = fallback([actual])
    assert 'playing' not in text.casefold()
    if outcome == 'completed':
        assert 'Track enqueued' in text
    elif outcome == 'rejected':
        assert 'dj permission required' in text and 'uncertain' not in text
    elif outcome == 'uncertain':
        assert 'not retried' in text


@pytest.mark.parametrize('failure', ['rejected', 'transport', 'model', 'deadline', 'active_deadline', 'repeat'])
def test_confirmed_tool_result_survives_followup_failure_without_reexecution(failure):
    async def scenario():
        action = {'kind': 'work_save', 'work_id': '', 'version': 0, 'title': 'groceries', 'body': 'milk', 'state': 'open'}
        execute = AsyncMock(return_value={'id': 'a'*32, 'version': 2, 'state': 'open'})
        if failure == 'rejected':
            execute.side_effect = ControllerRejected('Saved work changed. Read its latest version.')
        elif failure == 'transport':
            execute.side_effect = commands.UserFeedbackCheckFailure('connection reset')
        elif failure == 'active_deadline':
            execute.side_effect = TimeoutError
        chat = AsyncMock(side_effect=TimeoutError if failure == 'deadline' else
                         commands.UserFeedbackCheckFailure('model unavailable'))
        if failure == 'repeat':
            chat = AsyncMock(return_value=ChatResult(status='completed', action=action))
        result, receipts, research = await run(SimpleNamespace(chat_once=chat),
            SimpleNamespace(execute=execute, private_evidence=False), 'save milk', {'actions': {'work_save': {}}},
            ChatResult(action=action, status='completed'))
        execute.assert_awaited_once()
        assert result.status == 'completed' and not result.action and not research
        expected = {'rejected': 'rejected', 'transport': 'uncertain', 'active_deadline': 'uncertain'}.get(failure, 'completed')
        assert receipts[-1]['outcome'] == expected
        if expected == 'completed':
            assert 'saved your work at version 2' in result.reply
        elif expected == 'rejected':
            assert 'saved work changed' in result.reply and 'uncertain' not in result.reply
        else:
            assert 'not retried' in result.reply
    asyncio.run(scenario())


PLAY = {'kind': 'gene_command', 'action': 'play', 'argument': 'Sad Machine'}
QUEUED = {'done': True, 'action': 'play', 'output': 'Track Enqueued\nSad Machine\n04:10 until track playback: #2 in queue'}
READ = {'kind': 'read_recent', 'channel_id': '1', 'window': 'pins'}


async def play_turn(first, reply, steps=({'output': 'x'},), **actions):
    """The turn's model asks for `first`, then (if it is asked again) answers `reply`; returns (result, receipts, chat)."""
    execute = AsyncMock(side_effect=[*steps, QUEUED] if first is READ else [QUEUED])
    chat = AsyncMock(side_effect=[ChatResult(status='completed', action=PLAY), ChatResult(status='completed', reply=reply)]
                     if first is READ else [ChatResult(status='completed', reply=reply)])
    result, receipts, _ = await run(SimpleNamespace(chat_once=chat), SimpleNamespace(execute=execute, private_evidence=False, **actions),
                                    'play it', {'actions': {'gene_command': {}, 'read_recent': {}}}, ChatResult(status='completed', action=first))
    return result, receipts, chat


def test_a_plain_queued_play_is_answered_from_the_receipt_without_a_second_model_call():
    async def scenario():
        result, receipts, chat = await play_turn(PLAY, 'Now playing Sad Machine!')
        assert chat.await_count == 0 and len(receipts) == 1
        assert result.reply == 'queued Sad Machine (04:10 until track playback: #2 in queue).' and result.status == 'completed'
        result, _, chat = await play_turn(PLAY, 'unused', pending={'source': {}})  # A continued request still words its answer.
        assert chat.await_count == 1 and result.reply == 'unused'
    asyncio.run(scenario())


def test_a_play_after_another_step_still_gets_its_final_model_call_and_keeps_an_accurate_reply():
    async def scenario():
        result, receipts, chat = await play_turn(READ, 'queued it, the pinned post picked sad machine.')
        assert chat.await_count == 2 and len(receipts) == 2
        assert result.reply == 'queued it, the pinned post picked sad machine.'
        result, _, chat = await play_turn(READ, 'Now playing Sad Machine by Imaginary Artist.')
        assert chat.await_count == 2 and result.reply == 'queued Sad Machine (04:10 until track playback: #2 in queue).'  # Queued isn't playing.
    asyncio.run(scenario())


@pytest.mark.parametrize('model_failure,failure_stage', [(True, 'none'), (False, 'recording'),
                                                       (True, 'recording'), (False, 'verification')])
def test_saved_work_remains_persisted_after_reply_or_recording_failure_and_restart(monkeypatch, tmp_path, controls_api, model_failure, failure_stage):  # noqa: F811
    async def scenario():
        client, controls = controls_api
        fri, _, _, _ = harness(monkeypatch, tmp_path)
        calls = []
        async def api(method, path, body=None):
            calls.append(path)
            if path in ('/chat/turn', '/chat/turn/check') and failure_stage == 'recording':
                raise commands.UserFeedbackCheckFailure('Controller temporarily unavailable')
            if path == '/chat/context' and failure_stage == 'verification' and '/workspace/save' in calls:
                raise commands.UserFeedbackCheckFailure('Controller temporarily unavailable')
            response = client.request(method, path, headers=headers('fri'), json=body)
            if response.status_code >= 400:
                raise ControllerRejected(response.json()['detail'])
            return response.json()
        fri.api = api
        actual = event(user=20, channel=1, content='save milk and bread')
        actual.id = int(control_body()['source']['id'])
        actual.webhook_id = None
        actual.channel.fetch_message = AsyncMock(return_value=actual)
        fri.chat.respond = AsyncMock(side_effect=[
            ChatResult(status='completed', action={'kind': 'work_save', 'work_id': '', 'version': 0,
                'title': 'groceries', 'body': 'milk and bread', 'state': 'open'}),
            ChatResult(status='failed' if model_failure else 'completed', reply='saved it',
                       error='model disconnected' if model_failure else '')])
        try:
            result = await fri.talk(123, 1, 20, actual.content, 'public', event=actual)
            if failure_stage != 'none':
                assert 'your work was saved at version 1.' in result.reply
                assert 'couldn’t' in result.reply
                assert 'try again' not in result.reply.casefold()
            else:
                assert result.reply == 'saved your work at version 1 (open).'
                await fri.record_turn(result)  # The delivered reply is saved afterwards.
            restarted = Store(controls.store.path)
            from fri.state.fri_workspace_store import Workspace
            scope = {'guild_id': '123', 'user_id': '20', 'conversation_id': 'public:1'}
            work = Workspace(restarted).read(scope)['items']
            assert len(work) == 1
            assert Workspace(restarted).read(scope, work[0]['id'])['body'] == 'milk and bread'
            assert calls.count('/workspace/save') == 1
            context = restarted.chat_context('123', 'public:1', '20')
            if failure_stage != 'none':
                assert not context['turns']
            else:  # The member's own saved-work answer is retained verbatim, not as a breadcrumb.
                assert context['turns'][-1]['reply'] == 'saved your work at version 1 (open).'
                assert 'milk and bread' not in context['turns'][-1]['reply']
        finally:
            await fri.close()
    asyncio.run(scenario())


def test_later_failure_keeps_prior_saved_work_confirmation():
    evidence = [receipt('work_save', {'version': 3, 'state': 'open'}),
                receipt('prepare_post', {'blocked': 'Channel access changed'})]
    result = fallback(evidence)
    assert 'saved your work at version 3' in result and 'channel access changed' in result


@pytest.mark.parametrize('state,expected', [('cancelled', 'completed'), ('sending', 'rejected'), ('sent', 'rejected')])
def test_task_cancellation_fallback_never_claims_an_inflight_send_was_cancelled(state, expected):
    evidence = receipt('cancel_task', {'state': state})
    assert evidence['outcome'] == expected
    assert ('task cancelled.' in fallback([evidence])) is (state == 'cancelled')


def test_rejected_chat_record_does_not_publish_retrieved_private_read_results(monkeypatch, tmp_path):
    from compat_tests.shared_helpers import CONTEXT
    async def scenario():
        fri, _, _, _ = harness(monkeypatch, tmp_path)
        private_detail = 'unrelated private member evidence'
        async def api(method, path, value=None):
            if path == '/chat/context':
                return {**CONTEXT, 'revision': 0}
            if path == '/agent/admit':
                return {'allowed': True}
            if path in ('/chat/turn', '/chat/turn/check'):
                raise ControllerRejected('Privacy changed: '+private_detail)
            return {'ok': True}
        fri.api = api
        fri.chat.respond = AsyncMock(side_effect=[
            ChatResult(status='completed', action={'kind': 'read_recent', 'channel_id': '1', 'window': 'recent'}),
            ChatResult(status='completed', reply=private_detail)])
        try:
            actual = event(user=20, channel=1, content='read recent chat')
            result = await fri.talk(123, 1, 20, actual.content, 'public', event=actual)
            assert 'that check completed.' in result.reply
            assert private_detail not in result.reply and 'trance' not in result.reply
            assert not result.draft and not result.clarification
        finally:
            await fri.close()
    asyncio.run(scenario())


@pytest.mark.parametrize('failure', ['model', 'recording', 'access'])
def test_task_cancel_retains_confirmed_outcome_across_combined_turn_failures(social_api, monkeypatch, tmp_path, failure):  # noqa: F811
    from fri.state.fri_social_store import Social

    async def scenario():
        client, call = social_api
        social = Social(client.app.state.store)
        row = confirmed(social, 50)
        fri, _, _, _ = harness(monkeypatch, tmp_path)
        calls = []
        cancel_path = '/social/tasks/'+row['id']+'/cancel'

        async def api(method, path, body=None):
            calls.append(path)
            if failure == 'recording' and path in ('/chat/turn', '/chat/turn/check'):
                raise ControllerRejected('Privacy changed')
            if failure == 'access' and path == '/chat/context' and cancel_path in calls:
                raise commands.UserFeedbackCheckFailure('Controller unavailable')
            return await call(method, path, body)

        fri.api = api
        dm = Mock(spec=discord.DMChannel, id=999, history=Mock(return_value=AsyncMock()))
        message = Mock(spec=discord.Message, id=int(source(60).id),
            content='cancel my reminder to update the mods',
            author=SimpleNamespace(id=10, display_name='Member'), guild=None,
            channel=dm, webhook_id=None, attachments=[], embeds=[], edited_at=None)
        dm.fetch_message = AsyncMock(return_value=message)
        action = ChatResult(action={'kind': 'cancel_task', 'task_id': row['id']}, status='completed')
        fri.chat_once = AsyncMock(side_effect=[action,
            commands.UserFeedbackCheckFailure('model unavailable') if failure == 'model'
            else ChatResult(reply='cancelled', status='completed')])
        try:
            result = await fri.talk(123, 999, 10, message.content, 'private', event=message)
            assert 'task' in result.reply.casefold() and 'cancelled' in result.reply.casefold()
            assert 'update the mods' not in result.reply
            assert not result.draft and not result.social_preview
            assert calls.count(cancel_path) == 1
            restarted = Social(Store(client.app.state.store.path))
            assert restarted.reminder_list(DM)['items'][0]['state'] == 'cancelled'
            if failure != 'model':
                assert not client.app.state.store.chat_context('123', 'private:999', '10')['turns']
        finally:
            await fri.close()

    asyncio.run(scenario())


@pytest.mark.parametrize('text,argument,asked', [
    ('fri play Sad Machine', 'Sad Machine', 0), ('hey fri can you please play the song Sad Machine by Porter Robinson for us next',
                                                 'Porter Robinson Sad Machine', 0),
    ('<@123456789> play Sad Machine', 'Sad Machine', 0), ('<@!123456789> play Sad Machine', 'Sad Machine', 0),
    ('<@123456789> play Sad Machine 2', 'Sad Machine', 1),
    ('yo gene queue up some sad machine now', 'Sad Machine', 0), ('PUT ON that Sad Machine track, pls', 'sad machine', 0),
    ('fri skip this and play Sad Machine', 'Sad Machine', 1), ('fri play Sad Machine and Dreams', 'Sad Machine', 1),
    ('fri play Sad Machine, remind me at 9', 'Sad Machine', 1)])
def test_only_a_message_that_asks_for_one_song_is_answered_from_the_receipt(text, argument, asked):
    async def scenario():
        chat = AsyncMock(return_value=ChatResult(status='completed', reply='and the rest'))
        result, _, _ = await run(SimpleNamespace(chat_once=chat), SimpleNamespace(execute=AsyncMock(return_value=QUEUED), private_evidence=False),
                                 text, {'actions': {'gene_command': {}}}, ChatResult(status='completed', action={**PLAY, 'argument': argument}))
        assert chat.await_count == asked and result.reply.startswith('and the rest' if asked else 'queued Sad Machine')
    asyncio.run(scenario())


ALONE = [('gene_command', {'output': 'Track Enqueued\nDreams\n#1 in queue', 'done': True}, 'queued Dreams (#1 in queue).', 'gene returned a confirmed command result.'),
         ('gene_command', {'output': 'Skipped'}, 'gene returned:\nSkipped', 'gene returned a confirmed command result.'),
         ('gene_command', {'blocked': 'Join voice.'}, 'that step was rejected: join voice.', 'that step was rejected.'),
         ('gene_command', {'uncertain': 'No answer.'}, 'not sure that went through. no answer. it was not retried, so check it before asking again.',
          'completion is uncertain.'),
         ('work_save', {'version': 3, 'state': 'open'}, 'saved your work at version 3 (open).', 'your work was saved at version 3.'),
         ('schedule_task', {'task_kind': 'remind', 'due_discord': '<t:1:F>'}, 'scheduled that remind for <t:1:F>.', 'your task was scheduled.'),
         ('cancel_task', {'state': 'cancelled'}, 'task cancelled.', 'the task was cancelled.'),
         ('remember', {'saved': True}, 'noted.', 'that note was saved.'), ('forget', {'removed': {}}, 'forgot that one.', 'that note was removed.'),
         ('web_search', {'error': 'Search failed'}, 'that check failed: search failed', 'that check failed.'),
         ('web_search', {'answer': 'In March.'}, 'In March.', 'that check completed.')]
RECORD = '\ni couldn’t save this chat record. no action was repeated; check current status before repeating an action.'


@pytest.mark.parametrize('kind,value,said,kept', ALONE)
def test_one_receipts_replies_stay_byte_for_byte(kind, value, said, kept):
    assert fallback([receipt(kind, value)]) == said
    assert unrecorded([receipt(kind, value)]) == kept+RECORD


def test_every_action_is_reported_by_name_whatever_its_outcome():
    evidence = [receipt('gene_command', {'action': 'skip', 'blocked': 'DJ only.'}), receipt('web_search', {'error': 'Search failed'}),
                receipt('schedule_task', {'task_kind': 'remind', 'due_discord': '<t:1:F>'}),
                receipt('gene_command', {'action': 'play', 'uncertain': 'No answer.'}), receipt('list_tasks', {'items': ['private detail']})]
    assert fallback(evidence).splitlines() == [
        'skip: that step was rejected: dj only.', 'reminder: scheduled that remind for <t:1:F>.',
        'play: not sure that went through. no answer. it was not retried, so check it before asking again.',
        'check: that check completed but i lost my words explaining it. nothing was repeated, so ask me where it’s at.']
    assert unrecorded(evidence) == ('skip: that step was rejected.\nreminder: your task was scheduled.\nplay: completion is uncertain.\n'
                                    'check: that check completed.'+RECORD)


def test_long_results_never_cut_a_later_one_off():
    long = '🎵 words '*400
    evidence = [receipt('gene_command', {'action': 'queue', 'output': long}), receipt('gene_command', {'action': 'status', 'output': long}),
                receipt('gene_command', {'action': 'play', 'blocked': long}), receipt('gene_command', {'action': 'skip', 'uncertain': long}),
                receipt('cancel_task', {'state': 'cancelled'}), receipt('web_search', {'answer': long})]
    text = fallback(evidence)
    assert units(text) <= 1800
    starts = ['queue: gene returned:', 'status: gene returned:', 'play: that step was rejected:', 'skip: not sure that went through.',
              'cancel: task cancelled.', 'lookup: ']
    assert [text.find('\n'+start) for start in starts[1:]] == sorted(text.find('\n'+start) for start in starts[1:])
    assert text.startswith(starts[0]) and all('\n'+start in text for start in starts[1:])
