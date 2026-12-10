"""Exercise reply privacy together with current images, reminders and social erasure."""

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

from compat_tests.reply_helpers import workflow as workflow
from compat_tests.shared_helpers import CONTEXT
from compat_tests.test_fri_chat import response_event
from compat_tests.test_fri_conversation_context import dated
from compat_tests.test_fri_social import DM, PUBLIC, api, confirmed, future, source  # noqa: F401
from fri import feedback as commands
from fri.fri_actions import Actions
from fri.fri_chat import Chat, ChatResult
from fri.fri_social import available
from fri.state.fri_social_store import Social


@pytest.mark.parametrize('private', [False, True])
def test_reply_target_cannot_offer_or_create_persistent_reminder_or_plan(api, monkeypatch, tmp_path, private):  # noqa: F811
    async def scenario():
        fri, _, event, client, _ = await workflow(monkeypatch, tmp_path, api, private=private)
        kind = 'schedule_task' if private else 'plan_prepare'
        action = ({'kind': kind, 'task_kind': 'remind', 'body': 'Paddington game', 'local_time': future(), 'timezone': 'UTC'} if private else
                  {'kind': kind, 'title': 'Paddington', 'local_times': future()+'\n'+future(2), 'timezone': 'UTC'})
        captured = []
        async def respond(text, context):
            captured.append(context)
            return ChatResult(action=action, status='completed')
        fri.chat_once = AsyncMock(side_effect=respond)
        try:
            with pytest.raises(commands.UserFeedbackCheckFailure, match='not available'):
                await fri.talk(123, event.channel.id, 10, event.content, 'private' if private else 'public', event=event)
            # In the DM case the target is an unrecorded Fri reply: withheld from the model, fail closed.
            from fri.fri import UNAVAILABLE
            target = captured[0]['reply_target'][0]['text']
            assert target == UNAVAILABLE if private else target.startswith('Paddington')
            assert kind not in captured[0]['actions']
            with client.app.state.store.connection() as db:
                assert not db.execute('SELECT 1 FROM fri_reminders').fetchone()
                assert not db.execute('SELECT 1 FROM fri_tasks').fetchone()
                assert not db.execute('SELECT 1 FROM fri_plans').fetchone()
                assert 'Paddington' not in '\n'.join(db.iterdump())
        finally:
            await fri.close()
    asyncio.run(scenario())


def test_explicit_owned_reminder_cancellation_survives_incidental_reply_context(api, monkeypatch, tmp_path):  # noqa: F811
    async def scenario():
        fri, agent, event, client, _ = await workflow(monkeypatch, tmp_path, api)
        social = Social(client.app.state.store)
        reminder = confirmed(social, 1)
        event.content = 'fri cancel my reminder to update the mods'
        fri.chat_once = AsyncMock(side_effect=[
            ChatResult(action={'kind': 'cancel_task', 'task_id': reminder['id']}, status='completed'),
            ChatResult(reply='cancelled it', status='completed')])
        try:
            result = await fri.talk(123, 999, 10, event.content, 'private', event=event)
            assert result.reply == 'cancelled it'
            offered = fri.chat_once.await_args_list[0].args[1]['actions']
            assert 'cancel_task' in offered and 'schedule_task' not in offered
            assert social.reminder_list(DM)['items'][0]['state'] == 'cancelled'
            assert social.reminder_list(DM)['items'][0]['body'] == ''
            with client.app.state.store.connection() as db:
                assert 'Paddington' not in '\n'.join(db.iterdump())
            actions = Actions(agent, 10, 999, False)
            actions.event, actions.private_evidence = event, True
            actions.message = 'fri what do you think of that?'
            event.content = actions.message
            assert set(available(actions)) == {'list_tasks', 'cancel_task'}
        finally:
            await fri.close()
    asyncio.run(scenario())


def test_explicit_image_and_task_workflow_keeps_source_checks_and_schedules_at_once(api, monkeypatch, tmp_path):  # noqa: F811
    async def scenario():
        fri, _, event, client, _ = await workflow(monkeypatch, tmp_path, api, reply=False)
        event.content = 'fri what does this image show? also remind me tomorrow at noon UTC to update the mods'
        event.attachments = [SimpleNamespace(url='https://cdn.discordapp.com/attachments/999/1/test.png',
            content_type='image/png', size=100, width=100, height=100, is_spoiler=lambda: False)]
        loader = AsyncMock(return_value='data:image/png;base64,aGVsbG8=')
        monkeypatch.setattr('fri.fri_images.load_image', loader)
        fri.chat_once = AsyncMock(side_effect=[ChatResult(status='completed', action={
            'kind': 'schedule_task', 'task_kind': 'remind', 'body': 'update the mods', 'local_time': future(), 'timezone': 'UTC'}),
            ChatResult(status='completed', reply='that is a test image. reminder is set.')])
        try:
            result = await fri.talk(123, 999, 10, event.content, 'private', event=event)
            context = fri.chat_once.await_args_list[0].args[1]
            assert context['images'] == ['data:image/png;base64,aGVsbG8='] and context['reply_target'] == []
            assert 'schedule_task' in context['actions'] and not result.social_preview  # No preview or Confirm button.
            assert loader.await_count == 1
            row = Social(client.app.state.store).task_list(DM)['items'][0]
            assert (row['kind'], row['state'], row['body']) == ('remind', 'scheduled', 'update the mods')
            with client.app.state.store.connection() as db:
                assert 'data:image' not in '\n'.join(db.iterdump())
                assert 'cdn.discordapp.com' not in '\n'.join(db.iterdump())
        finally:
            await fri.close()
    asyncio.run(scenario())


@pytest.mark.parametrize('changed', ['target', 'image'])
def test_reply_and_image_guards_both_reject_changes_before_saved_answer(api, monkeypatch, tmp_path, changed):  # noqa: F811
    async def scenario():
        fri, _, event, client, target = await workflow(monkeypatch, tmp_path, api, private=False)
        event.content = 'fri what does this image show compared with that suggestion?'
        event.attachments = [SimpleNamespace(url='https://cdn.discordapp.com/attachments/456/1/test.png',
            content_type='image/png', size=100, width=100, height=100, is_spoiler=lambda: False)]
        monkeypatch.setattr('fri.fri_images.load_image', AsyncMock(return_value='data:image/png;base64,aGVsbG8='))
        async def respond(text, context):
            assert context['reply_target'] and context['images']
            if changed == 'target':
                target.content = 'changed suggestion'
            else:
                event.attachments = []
            return ChatResult(reply='a stale answer about Paddington', status='completed')
        fri.chat_once = AsyncMock(side_effect=respond)
        try:
            with pytest.raises(commands.UserFeedbackCheckFailure, match='conversation changed' if changed == 'target' else 'image'):
                await fri.talk(123, 456, 10, event.content, 'public', event=event)
            assert client.app.state.store.chat_context('123', 'public:456', '10')['turns'] == []
        finally:
            await fri.close()
    asyncio.run(scenario())


def test_text_provenance_and_images_coexist_in_the_same_billed_model_request():
    async def scenario():
        target = [{'source': source(public=True, user='30').model_dump(), 'text': 'a referenced suggestion'}]
        burst = [{'source': source(public=True).model_dump(), 'text': 'fri what does this image show?'}]
        seen = []
        def respond(request):
            payload = json.loads(request.content)
            seen.append(payload)
            content = payload['input'][-1]['content']
            supplied = json.loads(content[0]['text'])
            assert supplied['reply_target'] == dated(target) and supplied['message_burst'] == dated(burst)
            assert content[1] == {'type': 'input_image', 'image_url': 'data:image/png;base64,aGVsbG8=', 'detail': 'auto'}
            return httpx.Response(200, text='data: '+json.dumps(response_event(content=json.dumps({
                'reply': 'it shows an error', 'request_draft': None})))+'\n\n')
        chat = Chat(SimpleNamespace(access_token=lambda: 'fictional'), httpx.MockTransport(respond))
        result = await chat.respond('fri what does this image show?', {**CONTEXT,
            'reply_target': target, 'message_burst': burst, 'images': ['data:image/png;base64,aGVsbG8=']})
        assert result.status == 'completed' and result.counters['input_tokens'] == 100 and len(seen) == 1
    asyncio.run(scenario())


def test_forget_erases_personal_notes_and_social_rows_without_removing_other_members_work(store):
    social = Social(store)
    store.save_chat('123', 'private:999', '10', 0, 'I like Minecraft', 'noted', 'model', 'high',
                    notes=[{'category': 'games', 'evidence': 'I like Minecraft'}])
    social.reminder_prepare(DM, source(1), 0, 'update mods', future(), 'UTC')
    social.plan_prepare(PUBLIC, source(2, public=True), 0, 'Helldivers', future()+'\n'+future(2),
                        'UTC', 'help us choose times for Helldivers')
    other = {**DM, 'user_id': '11', 'conversation_id': 'private:1000'}
    social.reminder_prepare(other, source(3, user='11', channel='1000'), 0, 'keep this reminder', future(), 'UTC')
    store.personal_control('10', 'disable')
    assert store.chat_context('123', 'private:999', '10')['personal_memory'] == {'enabled': False, 'notes': []}
    with store.connection() as db:
        for table in ('fri_reminders', 'fri_plans', 'fri_plan_votes', 'fri_social_events', 'personal_notes', 'personal_note_removals'):
            assert not db.execute('SELECT 1 FROM '+table+' WHERE user_id=?', ('10',)).fetchone()
    assert social.reminder_list(other)['items'][0]['body'] == 'keep this reminder'
