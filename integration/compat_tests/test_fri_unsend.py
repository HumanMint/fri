"""Deleted and edited messages in Fri's live view, offline and against the real controller."""

import asyncio
import json
import logging
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import discord
import pytest

from compat_tests.mention_helpers import environment
from fri.fri_agent import Agent
from fri.fri_chat import ChatResult
from fri.privacy import clean

GONE = discord.NotFound(SimpleNamespace(status=404, reason='Not Found'), 'Unknown Message')


def bare_agent():
    return Agent(SimpleNamespace(owner_id=10, guild_id=123, workshop_id=456, user=SimpleNamespace(id=99), busy=set()))


def row(mid, user='20', **extra):
    return {'id': str(mid), 'user_id': user, 'name': 'member', 'text': f'line {mid}', 'at': time.time(),
            'revision': 0, 'gene_error': False, **extra}


def edited(mid, content, user=20, attachments=()):
    return SimpleNamespace(id=mid, content=content, author=SimpleNamespace(id=user), attachments=list(attachments))


def test_deleted_messages_leave_the_live_view_but_gene_errors_stay():
    agent = bare_agent()
    agent.recent[1].extend([row(1), row(2, user='99', fri=True, provenance=[]), row(3, user='77', gene_error=True),
                            row(4), row(5)])
    agent.unsend(1, [1, 2, 3])  # A member's line, Fri's own reply, and Gene's error post.
    assert [r['id'] for r in agent.recent[1]] == ['3', '4', '5']  # Gene's error waits for the investigation.
    agent.unsend(1, [4, 5])  # A bulk delete.
    assert [r['id'] for r in agent.recent[1]] == ['3']
    agent.unsend(8, [6])  # A channel Fri doesn't watch gains no key for attention to scan.
    assert 8 not in agent.recent
    assert set(agent.unsent) == {1, 2, 3, 4, 5}  # Only watched channels' and in-flight messages are kept.


def test_edits_refresh_a_members_row_as_they_left_it():
    agent = bare_agent()
    agent.recent[1].extend([row(1), row(2, user='99', fri=True, provenance=[]), row(3, user='77', gene_error=True),
                            row(4, attachments=['image'])])
    agent.edit(1, edited(1, 'fri tell mara her build   is   fine actually'))
    assert agent.recent[1][0]['text'] == clean('fri tell mara her build   is   fine actually', 4000)
    assert agent.recent[1][0]['revision'] == 0  # The privacy revision it was read under stays.
    agent.edit(1, edited(2, 'rewritten', user=99))  # Fri's and Gene's rows keep what they said.
    agent.edit(1, edited(3, 'rewritten', user=77))
    agent.edit(1, edited(1, 'someone else', user=21))  # Not the row's author.
    assert [r['text'] for r in agent.recent[1]][1:3] == ['line 2', 'line 3']
    assert 'someone else' not in agent.recent[1][0]['text']
    agent.edit(1, edited(4, '', attachments=['x']))  # Text taken out of an image post: the image stays.
    assert agent.recent[1][3]['text'] == ''
    agent.edit(1, edited(1, '   '))  # Nothing left to read.
    assert [r['id'] for r in agent.recent[1]] == ['2', '3', '4']
    agent.edit(8, edited(9, 'hello'))
    assert 8 not in agent.recent


def test_an_edit_refreshes_a_rows_attachment_kinds_too():
    """fri #91: an image edited out of a captioned post leaves the row's kinds with it."""
    def image(kind='image/png'):
        return SimpleNamespace(content_type=kind, is_spoiler=lambda: False)
    agent = bare_agent()
    agent.recent[1].extend([row(1, attachments=['image']), row(2, attachments=['image', 'gif']),
                            row(3, attachments=['image'])])
    agent.edit(1, edited(1, 'the caption stays'))
    assert agent.recent[1][0]['text'] == 'the caption stays' and 'attachments' not in agent.recent[1][0]
    agent.edit(1, edited(2, 'one of two', attachments=[image('image/gif')]))
    assert agent.recent[1][1]['attachments'] == ['gif']
    agent.edit(1, edited(3, ''))  # Uncaptioned, and every attachment gone: nothing left to read.
    assert [r['id'] for r in agent.recent[1]] == ['1', '2']


def test_fri_routes_raw_delete_and_edit_events_to_the_agent(monkeypatch, tmp_path):
    async def scenario():
        fri, agent, _, _, _, message, _, _ = environment(monkeypatch, tmp_path, channel_id=1)
        agent.recent[1].extend([row(1), row(2), row(3)])
        try:
            await fri.on_raw_message_delete(SimpleNamespace(channel_id=1, message_id=1))
            await fri.on_raw_bulk_message_delete(SimpleNamespace(channel_id=1, message_ids={2}))
            await fri.on_raw_message_edit(SimpleNamespace(channel_id=1, message=edited(3, 'changed my mind')))
            assert [(r['id'], r['text']) for r in agent.recent[1]] == [('3', 'changed my mind')]
        finally:
            await fri.close()
    asyncio.run(scenario())


def gated_debounce(monkeypatch):
    gate, real_sleep = asyncio.Event(), asyncio.sleep
    async def debounce(delay, *args, **kwargs):
        if delay == 1.5:
            await gate.wait()
        else:
            await real_sleep(delay, *args, **kwargs)
    monkeypatch.setattr('fri.fri_agent.asyncio.sleep', debounce)
    return gate, real_sleep


def test_a_message_deleted_mid_burst_leaves_it_and_the_rest_is_answered(monkeypatch, tmp_path):
    async def scenario():
        fri, agent, _, _, _, message, _, rows = environment(monkeypatch, tmp_path, channel_id=1)
        gate, real_sleep = gated_debounce(monkeypatch)
        regret, rest = message('fri mara is so annoying'), message('fri what is the seed for the village')
        tasks = [asyncio.create_task(agent.handle(regret))]
        try:
            await real_sleep(0.05)
            tasks.append(asyncio.create_task(agent.handle(rest)))
            await real_sleep(0.05)
            del rows[regret.id]
            await fri.on_raw_message_delete(SimpleNamespace(channel_id=1, message_id=regret.id))
            gate.set()
            await asyncio.wait_for(asyncio.gather(*tasks), 5)
            fri.chat_once.assert_awaited_once()
            assert 'annoying' not in str(fri.chat_once.await_args)
            rest.reply.assert_awaited_once()  # The model's answer, not "no longer available".
            assert rest.reply.await_args.args[0] == 'that meme is doing a lot of work'
            regret.reply.assert_not_awaited()
            assert all(r['id'] != str(regret.id) for r in agent.recent[1])
        finally:
            gate.set()
            await asyncio.gather(*tasks, return_exceptions=True)
            await fri.close()
    asyncio.run(scenario())


@pytest.mark.parametrize('waited', [False, True])
def test_a_deleted_forget_me_is_not_carried_out(monkeypatch, tmp_path, waited):
    # Deleting it may be taking it back, and an erasure can't be undone: as its recheck before running.
    async def scenario():
        fri, agent, store, _, _, message, _, rows = environment(monkeypatch, tmp_path, channel_id=1)
        gate, real_sleep = gated_debounce(monkeypatch)
        if waited:  # Deleted while it waited for the debounce...
            control = message('fri forget me')
            task = asyncio.create_task(agent.handle(control))
            await real_sleep(0.05)
        else:  # ...or before it came in, e.g. while it waited for an earlier reply to be saved.
            control = message('fri forget me')
            agent.handling[control.id] += 1
        del rows[control.id]
        await fri.on_raw_message_delete(SimpleNamespace(channel_id=1, message_id=control.id))
        if not waited:
            del agent.handling[control.id]
            task = asyncio.create_task(agent.handle(control))
        gate.set()
        try:
            await asyncio.wait_for(task, 5)
            assert store.chat_context('123', 'public:1', '20')['personal_memory']['enabled']
            control.reply.assert_not_awaited()
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            await fri.close()
    asyncio.run(scenario())


def test_a_partial_edit_drops_the_row_instead_of_crashing():
    agent = bare_agent()
    agent.recent[1].extend([row(1), row(2)])
    agent.edit(1, SimpleNamespace(id=1, content='half an update'))  # No author to check it against.
    assert [r['id'] for r in agent.recent[1]] == ['2']


def model(fri, tmp_path, respond):
    """Fri's own model call, with only the model replaced: `respond(context, ready)` runs its last checks."""
    from fri.fri import Fri
    fri.data = tmp_path
    fri.flush_usage = AsyncMock()
    async def signed_in(text, context, ready=None):
        return await respond(context, ready)
    async def call(text, context):
        return await Fri.chat_once(fri, text, context)
    fri.chat = SimpleNamespace(respond=signed_in)
    fri.chat_once = AsyncMock(side_effect=call)


async def delete(fri, rows, item):
    rows.pop(item.id, None)
    await fri.on_raw_message_delete(SimpleNamespace(channel_id=1, message_id=item.id))


def no_debounce(monkeypatch):
    real_sleep = asyncio.sleep
    async def instant(*args, **kwargs):
        await real_sleep(0)
    monkeypatch.setattr('fri.fri_agent.asyncio.sleep', instant)


async def heard(agent, item):
    """A member's line in the live view, as Fri hears it."""
    await agent.handle(item)
    assert any(r['id'] == str(item.id) for r in agent.recent[1])


@pytest.mark.parametrize('when', ['before', 'after'])
def test_another_members_deleted_message_never_reaches_the_model_or_the_reply(monkeypatch, tmp_path, caplog, when):
    caplog.set_level(logging.INFO, logger='fri')
    async def scenario():
        fri, agent, store, _, _, message, _, rows = environment(monkeypatch, tmp_path, channel_id=1)
        no_debounce(monkeypatch)
        regret = message('my landlord is ezra kim on 5th street lol', user=21)
        trigger = message('<@99> what did she just say')
        seen = []
        async def respond(context, ready):
            if when == 'before':  # Deleted after the live view was read, before the request.
                await delete(fri, rows, regret)
            await ready()
            seen.append([r['text'] for r in context.get('recent', [])])
            if when == 'after':  # Deleted while the model wrote its answer.
                await delete(fri, rows, regret)
            return ChatResult(status='completed', reply='she said her landlord is ezra kim')
        model(fri, tmp_path, respond)
        try:
            await heard(agent, regret)
            await asyncio.wait_for(agent.handle(trigger), 10)
            if when == 'before':
                assert not any('ezra' in text for text in seen[0])
                trigger.reply.assert_awaited_once()  # Answered without it.
            else:
                assert any('ezra' in text for text in seen[0])
                trigger.reply.assert_awaited_once()
                assert trigger.reply.await_args.args[0] == 'things changed while i was typing. ping me again and i’ll catch up.'
                assert not store.chat_context('123', 'public:1', '20')['turns']
                assert f'Mention 1/{trigger.id} not answered, told why: nearby message deleted' in caplog.messages
        finally:
            await fri.close()
    asyncio.run(scenario())


@pytest.mark.parametrize('whose', ['own', 'nearby'])
def test_a_message_deleted_while_its_reply_is_sent_is_not_saved(monkeypatch, tmp_path, whose):
    async def scenario():
        fri, agent, store, _, _, message, _, rows = environment(monkeypatch, tmp_path, channel_id=1)
        no_debounce(monkeypatch)
        regret = message('my landlord is ezra kim on 5th street lol', user=21)
        trigger = message('fri what do you think of that')
        async def respond(context, ready):
            await ready()
            return ChatResult(status='completed', reply='bold of them')
        model(fri, tmp_path, respond)
        async def sending(text, **kwargs):  # Discord takes the reply; the delete lands before the send returns.
            await delete(fri, rows, trigger if whose == 'own' else regret)
            return SimpleNamespace(id=trigger.id+100, content=text)
        trigger.reply.side_effect = sending
        record = AsyncMock(wraps=fri.record_turn)
        monkeypatch.setattr(fri, 'record_turn', record)
        try:
            await heard(agent, regret)
            await asyncio.wait_for(agent.handle(trigger), 10)
            trigger.reply.assert_awaited_once()  # The delivered reply stays.
            record.assert_not_awaited()  # The save doesn't: it would keep what was taken back.
            assert not store.chat_context('123', 'public:1', '20')['turns']
            assert str(trigger.id+100) not in {r['id'] for r in agent.recent[1]}
        finally:
            await fri.close()
    asyncio.run(scenario())


def test_deleted_messages_never_come_back_into_the_live_view(monkeypatch, tmp_path):
    async def scenario():
        fri, agent, _, _, _, message, _, rows = environment(monkeypatch, tmp_path, channel_id=1)
        no_debounce(monkeypatch)
        regret = message('ok fine i cheated on the quiz', user=21)
        incoming = agent.incoming
        async def slow_profile(item, *args, **kwargs):  # Deleted while its author's profile is read.
            profile = await incoming(item, *args, **kwargs)
            if item is regret:
                await delete(fri, rows, regret)
            return profile
        agent.incoming = slow_profile
        trigger = message('fri hey')
        sent = SimpleNamespace(id=trigger.id+100, content='that meme is doing a lot of work')
        trigger.reply = AsyncMock(return_value=sent)
        record_turn = fri.record_turn
        async def record(result, delivered=None, **kwargs):  # Fri's reply deleted, e.g. by a mod, while it saves.
            if delivered is sent:
                await fri.on_raw_message_delete(SimpleNamespace(channel_id=1, message_id=sent.id))
            return await record_turn(result, delivered, **kwargs)
        monkeypatch.setattr(fri, 'record_turn', record)
        try:
            await agent.handle(regret)
            await asyncio.wait_for(agent.handle(trigger), 10)
            trigger.reply.assert_awaited_once()
            assert {r['id'] for r in agent.recent[1]} == {str(trigger.id)}
        finally:
            await fri.close()
    asyncio.run(scenario())


@pytest.mark.parametrize('whose', ['nearby', 'own'])
def test_a_message_edited_while_it_comes_in_never_shows_the_model_its_old_words(monkeypatch, tmp_path, whose):
    async def scenario():
        fri, agent, _, _, _, message, _, rows = environment(monkeypatch, tmp_path, channel_id=1)
        no_debounce(monkeypatch)
        if whose == 'own':
            agent.dedicated = 1  # Fri's own channel: every message there is to Fri, "fri" or not.
        requests = []
        async def respond(context, ready):
            await ready()
            requests.append(json.dumps(context, default=str))
            return ChatResult(status='completed', reply='sure')
        model(fri, tmp_path, respond)
        regret = message('ok fine i cheated on the quiz', user=21)
        incoming = agent.incoming
        async def slow_profile(item, *args, **kwargs):  # Edited while its author's profile is read.
            if item is regret:
                current = SimpleNamespace(id=regret.id, channel=regret.channel, content='ok fine',
                    author=regret.author, attachments=[], edited_at=discord.utils.utcnow())
                rows[regret.id] = current
                await fri.on_raw_message_edit(SimpleNamespace(channel_id=1, message=current))
            return await incoming(item, *args, **kwargs)
        agent.incoming = slow_profile
        try:
            await asyncio.wait_for(agent.handle(regret), 10)
            assert not any('cheated' in r['text'] for r in agent.recent[1])
            if whose == 'nearby':  # Someone else's turn, with it in view.
                await asyncio.wait_for(agent.handle(message('fri hey')), 10)
                assert len(requests) == 1
            assert not any('cheated' in request for request in requests)
        finally:
            await fri.close()
    asyncio.run(scenario())

