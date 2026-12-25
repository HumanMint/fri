"""Real-controller invitation workflows, entirely synthetic and offline."""

import asyncio
import copy
import datetime as dt
import json
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, call, patch

import discord
import httpx
import pytest

from compat_tests.mention_helpers import (
    attachment,
    environment,
    mention_lines,
)
from compat_tests.shared_helpers import CONTEXT
from compat_tests.test_fri_chat import response_event
from compat_tests.test_fri_continuity import arm, origin
from fri.fri_actions import Actions
from fri.fri_addressing import explicit_mention
from fri.fri_agent import QUEUE_SECONDS
from fri.fri_chat import Chat, ChatResult
from fri.fri_errors import UNREACHABLE, ControllerUnavailable
from fri.fri_mentions import CONTEXT_CHANGED, NOTICES, Invitation
from fri.fri_notices import ReplyInProgress


@pytest.mark.parametrize('text', ['fri what do you think?', 'hey fri', '@everyone', '<@123>',
    '`<@99>`', '```<@99>```', '```\n<@99>', '> <@99>', '>>> quote\n<@99>',
    '"<@99>"', '“<@99>”', "'<@99>'", r'\<@99>', 'https://example.com/<@99>'])
def test_outside_noninvitations_do_nothing(monkeypatch, tmp_path, caplog, text):
    caplog.set_level(logging.INFO, logger='fri')
    async def scenario():
        fri, agent, _, _, channel, message, calls, _ = environment(monkeypatch, tmp_path)
        event = message(text)
        event.mentions = [fri.user]  # Even a parsed/forged token must pass the visible-token gate.
        assert not explicit_mention(event, 99)
        channel.history = Mock(side_effect=AssertionError('ambient history read'))
        try:
            await agent.handle(event)
            assert not calls and not agent.recent and not agent.active
            fri.chat_once.assert_not_awaited()
            event.reply.assert_not_awaited()
            assert f'Mention 8/{event.id} not answered: not a visible user mention' in caplog.messages
        finally:
            await fri.close()
    asyncio.run(scenario())


@pytest.mark.parametrize('configured_channel', [False, True])
@pytest.mark.parametrize('model_kind', ['reply', 'react', 'quiet'])
def test_ping_after_another_members_meme_gets_text_without_ambient_expansion(monkeypatch, tmp_path, configured_channel, model_kind):
    async def scenario():
        fri, agent, store, _, channel, message, calls, _ = environment(monkeypatch, tmp_path, channel_id=1 if configured_channel else 8)
        meme = message('public meme caption', user=30, age=15*60, attachments=[attachment(channel.id)])
        event = message('<@99> what do you think of that meme?')
        final = ChatResult(status='completed', response_kind=model_kind,
            reaction='👍' if model_kind == 'react' else None,
            reply='that meme is doing a lot of work' if model_kind == 'reply' else '')
        if configured_channel:
            async def respond(_, context):
                if not context.get('action_result'):
                    assert not context['invited_context'] and 'work_save' in context['actions']
                    return ChatResult(status='completed', action={'kind': 'read_recent', 'channel_id': str(channel.id), 'window': 'recent'})
                assert context['images'] and 'work_save' not in context['actions']
                assert 'image_search' not in context['actions']
                return final
            fri.chat_once.side_effect = respond
        else:
            fri.chat_once.return_value = final
        monkeypatch.setattr('fri.fri_images.load_image', AsyncMock(return_value='data:image/png;base64,aGVsbG8='))
        try:
            with patch('fri.fri_agent.asyncio.sleep', new=AsyncMock()):
                await agent.handle(event)
            event.reply.assert_awaited_once()
            assert event.reply.await_args.args[0]
            context = fri.chat_once.await_args.args[1]
            assert context['force_text_reply'] and not context['acknowledgments_enabled']
            assert context['invited_context'][0]['source']['user_id'] == '30'
            assert [read['event'].id for read in context['image_reads']] == [meme.id] and context['images']
            assert context['inspected_images'] == [{'images': [1], 'source': context['invited_context'][0]['source']}]
            assert context['invited_context'][0]['attachments'] == ['image']
            saved = store.chat_context('123', f'public:{channel.id}', '20')
            assert not saved['personal_memory']['notes']
            assert 'public meme caption' not in str(saved)
            # A configured channel's ping read its own channel: its reply is kept like a live-view reply.
            assert ('doing a lot' in str(saved)) == (configured_channel and model_kind == 'reply')
            assert sum(path == '/chat/mentions/admit' for path, _ in calls) == 1
            assert not any(path == '/agent/admit' for path, _ in calls)
            assert agent.state['channels'] == ['1']
            if not configured_channel:
                assert set(context['actions']) == {'web_search'}
                assert not agent.recent and not agent.active and not agent.bursts.rows
                assert not any(path.startswith(('/controls', '/workspace', '/social')) for path, _ in calls)
                # Only for the privacy revision the ping came in under, then to check it before sending.
                assert sum(path == '/agent/context' for path, _ in calls) == 2
        finally:
            await fri.close()
    asyncio.run(scenario())


@pytest.mark.parametrize('failure', ['old', 'bot', 'webhook', 'foreign_guild', 'foreign_source', 'permission', 'disabled'])
def test_invalid_invitation_fails_before_model(monkeypatch, tmp_path, caplog, failure):
    caplog.set_level(logging.INFO, logger='fri')
    async def scenario():
        fri, agent, _, _, channel, message, calls, rows = environment(monkeypatch, tmp_path)
        event = message(age=301 if failure == 'old' else 0)
        if failure == 'bot':
            event.author.bot = True
        elif failure == 'webhook':
            event.webhook_id = 999
        elif failure == 'foreign_guild':
            event.guild = SimpleNamespace(id=777)
        elif failure == 'foreign_source':
            changed = copy.copy(event)
            changed.author = SimpleNamespace(id=30, display_name='forged', bot=False)
            rows[event.id] = changed
        elif failure == 'permission':
            channel.permissions_for = lambda _: discord.Permissions.none()
        elif failure == 'disabled':
            agent.config['enabled'] = False
        try:
            await agent.handle(event)
            # Nothing is admitted. A notice reads only the author's privacy revision, before and after its
            # checks, to see if they erase meanwhile.
            reads = {'old': 2, 'foreign_source': 1}.get(failure, 0)
            assert [path for path, _ in calls] == ['/agent/context']*reads
            fri.chat_once.assert_not_awaited()
            # A member's dropped mention says why in the log, by message ID only. Bots and webhooks aren't members.
            reason = {'old': 'stale event', 'bot': None, 'webhook': None,
                      'foreign_guild': 'outside the main server', 'foreign_source': 'message changed',
                      'permission': 'missing permissions', 'disabled': 'fri disabled'}[failure]
            logged = [line for line in caplog.messages if line.startswith('Mention ')]
            if failure == 'old':  # A ping that's still there hears why, never what it said.
                assert event.reply.await_args.args == (NOTICES['stale event'],)
                assert logged == [f'Mention {channel.id}/{event.id} not answered, told why: stale event']
            else:  # Another author's message, or access Fri no longer has, gets nothing.
                event.reply.assert_not_awaited()
                assert logged == ([f'Mention {channel.id}/{event.id} not answered: {reason}'] if reason else [])
            assert not any('what do you think' in line for line in caplog.messages)
        finally:
            await fri.close()
    asyncio.run(scenario())


@pytest.mark.parametrize('when', ['before', 'during'])
def test_a_mention_behind_a_running_reply_is_answered_after_it(monkeypatch, tmp_path, caplog, when):
    caplog.set_level(logging.INFO, logger='fri')
    async def scenario():
        fri, agent, _, _, _, message, calls, _ = environment(monkeypatch, tmp_path)
        event = message('<@99> you there?')
        notice = SimpleNamespace(id=event.id+9, channel=event.channel, delete=AsyncMock())
        replies = []
        async def reply(text, **kwargs):
            replies.append(text)
            if text == str(ReplyInProgress()):
                fri.busy.discard(20)  # The earlier reply finishes after this mention starts waiting.
                return notice
            return SimpleNamespace(id=event.id+1, content=text)
        event.reply.side_effect = reply
        if when == 'before':
            fri.busy.add(20)  # An earlier reply to the same member (here, its panel) is still running.
        else:  # The panel reply starts after this mention's turn began, right before it talks.
            talk, raced = fri.talk, []
            async def racing(*args, **kwargs):
                if not raced:
                    raced.append(True)
                    fri.busy.add(20)
                    asyncio.get_running_loop().call_later(0.05, fri.busy.discard, 20)
                    raise ReplyInProgress()
                return await talk(*args, **kwargs)
            fri.talk = racing
        try:
            await agent.handle(event)
            assert replies == [str(ReplyInProgress()), 'that meme is doing a lot of work']
            assert any(path == '/chat/turn' for path, _ in calls)
            notice.delete.assert_awaited_once()  # The waiting notice goes once the answer lands.
            assert not mention_lines(caplog)
        finally:
            await fri.close()
    asyncio.run(scenario())


def test_a_message_waiting_behind_a_stuck_reply_hears_why(monkeypatch, tmp_path, caplog):
    caplog.set_level(logging.INFO, logger='fri')
    async def scenario():
        fri, agent, _, _, _, message, _, _ = environment(monkeypatch, tmp_path)
        event = message('<@99> you there?', age=QUEUE_SECONDS-0.2)
        event.reply.return_value = SimpleNamespace(id=event.id+1, channel=event.channel, delete=AsyncMock())
        fri.busy.add(20)  # An earlier reply that doesn't finish in time.
        try:
            await agent.handle(event)
            fri.chat_once.assert_not_awaited()
            assert [item.args for item in event.reply.await_args_list] == [
                (str(ReplyInProgress()),), (NOTICES['stale event'],)]
            assert mention_lines(caplog) == [
                f'Mention 8/{event.id} not answered, told why: earlier reply still running']
            assert 20 not in agent.turns.holders and 20 not in agent.turns.arrived
        finally:
            await fri.close()
    asyncio.run(scenario())


def test_messages_that_come_in_mid_reply_are_answered_in_order(monkeypatch, tmp_path):
    async def scenario():
        fri, agent, _, _, _, message, _, _ = environment(monkeypatch, tmp_path, channel_id=1)
        first, second, third = (message(f'fri question {n}') for n in (1, 2, 3))
        started, finish, answered = asyncio.Event(), asyncio.Event(), []
        async def answer(text, context):
            if not started.is_set():
                started.set()
                await finish.wait()
            return ChatResult(status='completed', reply='answer to '+text)
        fri.chat_once.side_effect = answer
        for item in (first, second, third):
            item.reply.side_effect = lambda text, item=item, **_: (answered.append((item.id, text)) or
                                                                  SimpleNamespace(id=item.id+1, content=text, channel=item.channel,
                                                                                  delete=AsyncMock()))
        pause = asyncio.sleep  # The burst debounce is skipped below; this test's own waits aren't.
        try:
            with patch('fri.fri_agent.asyncio.sleep', new=AsyncMock()):
                tasks = [asyncio.create_task(agent.handle(first))]
                await started.wait()
                for item in (second, third):
                    tasks.append(asyncio.create_task(agent.handle(item)))
                    while not any(row[0] == item.id for row in answered):
                        await pause(0.01)  # Its waiting notice.
                finish.set()
                await asyncio.gather(*tasks)
            texts = [(mid, text) for mid, text in answered if text.startswith('answer to')]
            assert texts == [(first.id, 'answer to fri question 1'), (second.id, 'answer to fri question 2'),
                             (third.id, 'answer to fri question 3')]
        finally:
            finish.set()
            await fri.close()
    asyncio.run(scenario())


def test_a_message_waiting_its_turn_is_dropped_if_its_author_erases(monkeypatch, tmp_path, caplog):
    caplog.set_level(logging.INFO, logger='fri')
    async def scenario():
        fri, agent, store, _, _, message, _, _ = environment(monkeypatch, tmp_path)
        event = message('<@99> you there?')
        async def reply(text, **kwargs):
            store.personal_control('20', 'disable')  # Erased through Gene or Red while it waits.
            fri.busy.discard(20)
            return SimpleNamespace(id=event.id+1, channel=event.channel, delete=AsyncMock())
        event.reply.side_effect = reply
        fri.busy.add(20)
        try:
            await agent.handle(event)
            fri.chat_once.assert_not_awaited()
            assert [item.args for item in event.reply.await_args_list] == [(str(ReplyInProgress()),)]
            assert mention_lines(caplog) == [f'Mention 8/{event.id} not answered: author privacy changed']
            assert 20 not in agent.turns.holders and 20 not in agent.turns.arrived
        finally:
            await fri.close()
    asyncio.run(scenario())


@pytest.mark.parametrize('channel_id', [1, 8])
def test_no_notice_goes_out_after_the_author_erases_through_gene(monkeypatch, tmp_path, caplog, channel_id):
    caplog.set_level(logging.INFO, logger='fri')
    async def scenario():
        fri, agent, store, _, _, message, calls, _ = environment(monkeypatch, tmp_path, channel_id=channel_id)
        event = message()
        async def answer(*_):
            store.personal_control('20', 'disable')  # Not through Fri, so no forget() here.
            return ChatResult(status='completed', reply='a reply built before the erasure')
        fri.chat_once.side_effect = answer
        try:
            with patch('fri.fri_agent.asyncio.sleep', new=AsyncMock()):
                await agent.handle(event)
            event.reply.assert_not_awaited()
            assert not any(path == '/chat/turn' for path, _ in calls)
            assert len(mention_lines(caplog)) == 1
            assert ' not answered: reply withheld: ' in mention_lines(caplog)[0]
        finally:
            await fri.close()
    asyncio.run(scenario())


def test_a_controller_outage_as_a_configured_ping_comes_in_says_so(monkeypatch, tmp_path, caplog):
    caplog.set_level(logging.INFO, logger='fri')
    async def scenario():
        fri, agent, _, _, _, message, _, _ = environment(monkeypatch, tmp_path, channel_id=1)
        event = message('<@99> you there?')
        agent.profile = AsyncMock(side_effect=ControllerUnavailable(UNREACHABLE))
        try:
            with pytest.raises(ControllerUnavailable):
                await agent.handle(event)
            assert [item.args for item in event.reply.await_args_list] == [(UNREACHABLE,)]
            fri.chat_once.assert_not_awaited()
            assert mention_lines(caplog) == []
        finally:
            await fri.close()
    asyncio.run(scenario())


def test_a_forget_me_ping_hears_about_an_outage(monkeypatch, tmp_path, caplog):
    caplog.set_level(logging.INFO, logger='fri')
    async def scenario():
        fri, agent, _, _, _, message, _, _ = environment(monkeypatch, tmp_path, channel_id=1)
        event = message('<@99> forget me')
        agent.profile = AsyncMock(side_effect=ControllerUnavailable(UNREACHABLE))
        try:
            with pytest.raises(ControllerUnavailable):
                await agent.handle(event)
            assert [item.args for item in event.reply.await_args_list] == [(UNREACHABLE,)]
            assert mention_lines(caplog) == []
        finally:
            await fri.close()
    asyncio.run(scenario())


def test_a_dm_that_comes_in_during_an_outage_gets_the_outage_notice(monkeypatch, tmp_path):
    async def scenario():
        fri, agent, _, _, _, message, _, _ = environment(monkeypatch, tmp_path)
        agent.config['support_dms'] = True
        agent.member = AsyncMock(return_value=SimpleNamespace(id=20))
        agent.profile = AsyncMock(side_effect=ControllerUnavailable(UNREACHABLE))
        event = message('hey')
        event.guild = None
        try:
            with pytest.raises(ControllerUnavailable):
                await agent.handle(event)
            assert [item.args for item in event.reply.await_args_list] == [(UNREACHABLE,)]
            fri.chat_once.assert_not_awaited()
        finally:
            await fri.close()
    asyncio.run(scenario())


@pytest.mark.parametrize('text', ['fri still there?', '<@99> still there?'])
def test_a_stale_cached_row_does_not_drop_a_message_sent_after_the_erasure(monkeypatch, tmp_path, caplog, text):
    caplog.set_level(logging.INFO, logger='fri')
    async def scenario():
        fri, agent, store, _, _, message, _, _ = environment(monkeypatch, tmp_path, channel_id=1)
        earlier = message('fri remember the private marker', age=30)
        earlier.reply.return_value = SimpleNamespace(id=earlier.id+1, content='got it')
        event = message(text)
        event.reply.return_value = SimpleNamespace(id=event.id+1, content='still here')
        fri.chat_once.return_value = ChatResult(status='completed', reply='still here')
        try:
            with patch('fri.fri_agent.asyncio.sleep', new=AsyncMock()):
                await agent.handle(earlier)
                assert agent.recent[1]  # Cached under the revision before the erasure...
                store.clear_chats('20')  # ...which they then clear through Gene, not Fri.
                await agent.handle(event)
            assert [item.args for item in event.reply.await_args_list] == [('still here',)]
            assert 'private marker' not in str(fri.chat_once.await_args.args[1])
            assert not mention_lines(caplog)
        finally:
            await fri.close()
    asyncio.run(scenario())


def test_a_burst_does_not_carry_messages_from_before_an_erasure(monkeypatch, tmp_path, caplog):
    caplog.set_level(logging.INFO, logger='fri')
    async def scenario():
        fri, agent, store, _, _, message, _, _ = environment(monkeypatch, tmp_path, channel_id=1)
        first, second = message('<@99> remember the private marker'), message('fri anyway, hi')
        second.reply.return_value = SimpleNamespace(id=second.id+1, content='hi')
        fri.chat_once.return_value = ChatResult(status='completed', reply='hi')
        debounced, real_sleep = asyncio.Event(), asyncio.sleep
        async def debounce(_):
            await debounced.wait()
        async def grouped(event):
            while agent.bursts.group(event) is None:
                await real_sleep(0.01)
        try:
            with patch('fri.fri_agent.asyncio.sleep', new=debounce):
                tasks = [asyncio.create_task(agent.handle(first))]
                await asyncio.wait_for(grouped(first), 5)
                store.clear_chats('20')  # Through Gene, between the two.
                tasks.append(asyncio.create_task(agent.handle(second)))
                await asyncio.wait_for(grouped(second), 5)
                debounced.set()
                await asyncio.wait_for(asyncio.gather(*tasks), 5)
            fri.chat_once.assert_awaited_once()
            assert 'private marker' not in str(fri.chat_once.await_args)
            assert [item.args for item in second.reply.await_args_list] == [('hi',)]
            first.reply.assert_not_awaited()
            assert mention_lines(caplog) == [f'Mention 1/{first.id} not answered: author privacy changed']
        finally:
            debounced.set()
            await fri.close()
    asyncio.run(scenario())


def test_a_privacy_control_in_a_burst_is_carried_out_and_the_rest_answered(monkeypatch, tmp_path):
    async def scenario():
        fri, agent, _, _, _, message, _, _ = environment(monkeypatch, tmp_path, channel_id=1)
        control, after = message('fri forget me'), message('<@99> lol ok')
        control.reply.return_value = SimpleNamespace(id=control.id+1, content='done')
        after.reply.return_value = SimpleNamespace(id=after.id+1, content='ok')
        fri.chat_once.return_value = ChatResult(status='completed', reply='ok')
        debounced, real_sleep = asyncio.Event(), asyncio.sleep
        async def debounce(_):
            await debounced.wait()
        async def grouped(event):
            while agent.bursts.group(event) is None:
                await real_sleep(0.01)
        try:
            with patch('fri.fri_agent.asyncio.sleep', new=debounce):
                tasks = [asyncio.create_task(agent.handle(control))]
                await asyncio.wait_for(grouped(control), 5)
                tasks.append(asyncio.create_task(agent.handle(after)))
                await asyncio.wait_for(grouped(after), 5)
                debounced.set()
                await asyncio.wait_for(asyncio.gather(*tasks), 5)
            assert control.reply.await_args.args[0].startswith('done. i erased our saved chats')
            assert not (await agent.profile(1, 20))['enabled']
            assert 'forget me' not in str(fri.chat_once.await_args_list)
        finally:
            debounced.set()
            await fri.close()
    asyncio.run(scenario())


@pytest.mark.parametrize('kind', ['by name', 'ping', 'outside ping', 'dm'])
def test_a_message_whose_arrival_read_spans_their_forget_me_never_reaches_the_model(monkeypatch, tmp_path, caplog, kind):
    caplog.set_level(logging.INFO, logger='fri')
    async def scenario():
        channel_id = 8 if kind == 'outside ping' else 1
        fri, agent, store, _, _, message, calls, _ = environment(monkeypatch, tmp_path, channel_id=channel_id)
        event = message(('<@99> ' if 'ping' in kind else 'fri ')+'remember the private marker')
        if kind == 'dm':
            agent.config['support_dms'] = True
            agent.member = AsyncMock(return_value=SimpleNamespace(id=20))
            event.guild = None
        fri.chat_once.return_value = ChatResult(status='completed', reply='noted')
        profile, erased = agent.profile, False
        async def slow(channel, user):
            nonlocal erased
            if user == 20 and not erased:  # Their 'forget me' runs before this read comes back.
                erased = True
                agent.forget(20, erased=True)
                store.clear_chats('20')
            return await profile(channel, user)
        agent.profile = slow
        try:
            with patch('fri.fri_agent.asyncio.sleep', new=AsyncMock()):
                await agent.handle(event)
            assert erased
            fri.chat_once.assert_not_awaited()
            event.reply.assert_not_awaited()
            assert not any(row['id'] == str(event.id) for rows in agent.recent.values() for row in rows)
            assert not any(path == '/chat/turn' for path, _ in calls)
            if 'ping' in kind:
                assert mention_lines(caplog) == [f'Mention {channel_id}/{event.id} not answered: author privacy changed']
        finally:
            await fri.close()
    asyncio.run(scenario())


def test_a_dm_from_someone_who_just_left_is_not_answered_from_the_cache(monkeypatch, tmp_path):
    async def scenario():
        fri, agent, _, _, _, message, calls, _ = environment(monkeypatch, tmp_path)
        agent.config['support_dms'] = True
        present = SimpleNamespace(id=20)
        agent.member = AsyncMock(side_effect=lambda *_, fresh=False, **__: None if fresh else present)
        event = message('what is ash working on?')
        event.guild = None
        fri.chat_once.return_value = ChatResult(status='completed', reply='an answer')
        try:
            with patch('fri.fri_agent.asyncio.sleep', new=AsyncMock()):
                await agent.handle(event)
            fri.chat_once.assert_not_awaited()
            event.reply.assert_not_awaited()
            assert not any(path == '/chat/context' for path, _ in calls)
        finally:
            await fri.close()
    asyncio.run(scenario())


@pytest.mark.parametrize('stays', [True, False])
def test_a_queued_dm_needs_a_current_member_when_its_turn_comes(monkeypatch, tmp_path, stays):
    async def scenario():
        fri, agent, _, _, _, message, calls, _ = environment(monkeypatch, tmp_path)
        agent.config['support_dms'] = True
        present = SimpleNamespace(id=20)
        agent.member = AsyncMock(return_value=present)
        event = message('what is ash working on?')
        event.guild = None
        event.reply.return_value = SimpleNamespace(channel=event.channel, id=event.id+1, content='hold on', delete=AsyncMock())
        fri.chat_once.return_value = ChatResult(status='completed', reply='an answer')
        fri.busy.add(20)  # A reply to them that's still going, so this waits its turn.
        real_sleep = asyncio.sleep
        try:
            with patch('fri.fri_agent.asyncio.sleep', new=AsyncMock()):
                task = asyncio.create_task(agent.handle(event))
                while not event.reply.await_count:  # Told to hold on.
                    await real_sleep(0.01)
                if not stays:  # They leave the server meanwhile.
                    agent.member = AsyncMock(side_effect=lambda *_, fresh=False, **__: None if fresh else present)
                fri.busy.discard(20)
                await asyncio.wait_for(task, 5)
            texts = [item.args[0] for item in event.reply.await_args_list]
            if stays:
                fri.chat_once.assert_awaited_once()
                assert texts == [str(ReplyInProgress()), 'an answer']
            else:  # Checked fresh, not from the cache their arrival filled.
                fri.chat_once.assert_not_awaited()
                assert not any(path == '/chat/context' for path, _ in calls)
                assert texts == [str(ReplyInProgress())]
                assert agent.member.await_args_list == [call(20, fresh=True)]
        finally:
            await fri.close()
    asyncio.run(scenario())


def test_a_mention_in_an_overlong_burst_says_why(monkeypatch, tmp_path, caplog, fast_waits):
    caplog.set_level(logging.INFO, logger='fri')
    async def scenario():
        fri, agent, _, _, _, message, _, _ = environment(monkeypatch, tmp_path, channel_id=1)
        first, rest = message('<@99> hey', age=1), [message(f'and {n}') for n in range(5)]
        try:
            tasks = []
            for event in (first, *rest[:-1]):
                tasks.append(asyncio.create_task(agent.handle(event)))
                while not agent.bursts.group(event):
                    await asyncio.sleep(0.01)
            await agent.handle(rest[-1])  # The sixth: the burst is dropped, and this one says so.
            await asyncio.gather(*tasks)
            first.reply.assert_not_awaited()
            assert 'at most five messages' in rest[-1].reply.await_args.args[0]
            fri.chat_once.assert_not_awaited()
            assert mention_lines(caplog) == [f'Mention 1/{first.id} not answered: burst too long']
        finally:
            await fri.close()
    asyncio.run(scenario())


@pytest.mark.parametrize('forgotten', [False, True])
@pytest.mark.parametrize('when', ['profile', 'burst', 'reply', 'cancelled'])
def test_a_redelivery_while_the_first_copy_is_handled_is_ignored(monkeypatch, tmp_path, caplog, fast_waits, when,
                                                                 forgotten):
    # Discord can deliver the same event twice. The first copy, or the burst holding it, answers.
    caplog.set_level(logging.INFO, logger='fri')
    async def scenario():
        fri, agent, _, _, _, message, _, _ = environment(monkeypatch, tmp_path, channel_id=1)
        event, later = message('<@99> hey', age=1), message('you around?')
        held, release, profile = asyncio.Event(), asyncio.Event(), agent.profile
        async def slow_profile(*args):
            if when == 'profile' and not held.is_set():
                held.set()
                await release.wait()
            return await profile(*args)
        agent.profile = slow_profile
        async def slow_reply(content, **kwargs):
            held.set()
            await release.wait()
            return SimpleNamespace(id=later.id+1, content=content)
        later.reply.side_effect = slow_reply
        tasks = [asyncio.create_task(agent.handle(event))]
        try:
            if when == 'profile':
                await asyncio.wait_for(held.wait(), 5)
            else:
                while not agent.bursts.group(event):
                    await asyncio.sleep(0.01)
            if when == 'reply':  # The burst's last message is replying for both.
                tasks.append(asyncio.create_task(agent.handle(later)))
                await asyncio.wait_for(held.wait(), 5)
            if forgotten:  # Pushed out of the delivered record (by age or count) while still in flight.
                agent.delivered.clear()
            await asyncio.wait_for(agent.handle(copy.copy(event)), 1)  # Ignored at once.
            if when == 'cancelled':
                tasks[0].cancel()
            release.set()
            await asyncio.gather(*tasks, return_exceptions=True)
            if when == 'cancelled':
                event.reply.assert_not_awaited()
                assert mention_lines(caplog) == [f'Mention 1/{event.id} not answered: CancelledError']
            else:
                (later if when == 'reply' else event).reply.assert_awaited_once()
                assert fri.chat_once.await_count == 1 and mention_lines(caplog) == []
                if when == 'reply':
                    event.reply.assert_not_awaited()
            assert agent.misses == {}
        finally:
            release.set()
            await asyncio.gather(*tasks, return_exceptions=True)
            await fri.close()
    asyncio.run(scenario())




@pytest.mark.parametrize('configured_channel', [False, True])
def test_nicknamed_members_mention_matches_its_fetched_copy(monkeypatch, tmp_path, configured_channel):
    # The gateway event carries the author's server member, so it shows their nickname. A REST
    # fetch has no member data and Fri caches no members, so it shows their global name.
    async def scenario():
        fri, agent, _, _, channel, message, calls, rows = environment(
            monkeypatch, tmp_path, channel_id=1 if configured_channel else 8)
        event = message('<@99> you there?')
        event.author = SimpleNamespace(id=20, display_name='server nickname', bot=False)
        fetched = copy.copy(event)
        fetched.author = SimpleNamespace(id=20, display_name='global name', bot=False)
        rows[event.id] = fetched
        try:
            with patch('fri.fri_agent.asyncio.sleep', new=AsyncMock()):
                await agent.handle(event)
            event.reply.assert_awaited_once()
            assert event.reply.await_args.args[0] == 'that meme is doing a lot of work'
            assert sum(path == '/chat/mentions/admit' for path, _ in calls) == 1
            assert sum(path == '/chat/turn' for path, _ in calls) == 1
        finally:
            await fri.close()
    asyncio.run(scenario())


@pytest.mark.parametrize('change', ['privacy', 'source_edit', 'permission', 'settings'])
def test_revocation_during_answer_never_sends_or_saves_context(monkeypatch, tmp_path, caplog, change):
    caplog.set_level(logging.INFO, logger='fri')
    async def scenario():
        fri, agent, store, controller, channel, message, calls, rows = environment(monkeypatch, tmp_path)
        previous = message('another member private phrase', user=30, age=60)
        event = message()
        async def answer(*_):
            if change == 'privacy':
                store.personal_control('30', 'disable')
            elif change == 'source_edit':
                edited = copy.copy(previous)
                edited.content = 'changed'
                rows[previous.id] = edited
            elif change == 'permission':
                channel.permissions_for = lambda _: discord.Permissions.none()
            else:
                controller.update({'voice_notes': 'changed'}, 1, '10')
            return ChatResult(status='completed', reply='another member private phrase')
        fri.chat_once.side_effect = answer
        try:
            await agent.handle(event)
            assert not any(path == '/chat/turn' for path, _ in calls)
            reason = {'privacy': 'check failed: ControllerRejected', 'source_edit': 'nearby message changed',
                      'permission': 'missing permissions', 'settings': 'check failed: ControllerRejected'}[change]
            if change == 'permission':  # Fri can't answer there any more, so it doesn't.
                event.reply.assert_not_awaited()
                assert mention_lines(caplog) == [
                    f'Mention {channel.id}/{event.id} not answered: reply withheld: {reason}']
            else:  # A fixed notice, never the reply or what it drew on.
                assert [item.args for item in event.reply.await_args_list] == [(CONTEXT_CHANGED,)]
                assert mention_lines(caplog) == [
                    f'Mention {channel.id}/{event.id} not answered, told why: reply withheld: {reason}']
        finally:
            await fri.close()
    asyncio.run(scenario())


def test_a_nearby_member_who_forgets_while_fri_signs_in_never_reaches_the_model(monkeypatch, tmp_path):
    async def scenario():
        fri, agent, store, _, channel, message, calls, rows = environment(monkeypatch, tmp_path)
        message('ash says: the surprise party is friday', user=30, age=60)
        event = message('<@99> what did ash just say?')
        sent = []

        def access_token():
            store.erase_user('30')  # Forgets after Fri read the channel, while it signs in.
            return 'fictional'
        fri.chat = Chat(SimpleNamespace(access_token=access_token), httpx.MockTransport(
            lambda request: sent.append(request) or httpx.Response(500)))
        del fri.chat_once  # Fri's own model call, with the checks it runs once signed in.
        try:
            await agent.handle(event)
            assert sent == []  # Refused before the request, not only before the reply.
            # The ping still stands, so it hears the fixed line, never what changed or who.
            assert [item.args for item in event.reply.await_args_list] == [(CONTEXT_CHANGED,)]
            assert not any(path == '/chat/turn' for path, _ in calls)
        finally:
            await fri.close()
    asyncio.run(scenario())


def test_outside_invitation_preserves_cooldown_and_blocks_all_nonweb_actions(monkeypatch, tmp_path, caplog):
    caplog.set_level(logging.INFO, logger='fri')
    async def scenario():
        fri, agent, _, _, _, message, _, _ = environment(monkeypatch, tmp_path)
        event = message()
        try:
            invitation = await Invitation.create(agent, event)
            await invitation.admit()
            actions = Actions(agent, 20, 8, True)
            actions.invitation, actions.event, actions.scope = invitation, event, invitation.granted_scope()
            actions.message = 'what do you think?'
            for kind in ('gene_command', 'gene_diagnose', 'prepare_post', 'preview_voice', 'read_recent', 'image_search', 'reminder_prepare'):
                assert 'blocked' in await actions.execute({'kind': kind})
            events = [message() for _ in range(20)]
            for item in events:
                await agent.handle(item)
            assert fri.chat_once.await_count < 20
            assert any(e.reply.await_args and 'recharge' in e.reply.await_args.args[0] for e in events)
            later = message()  # The notice shows once; later pings in the cooldown get a low battery.
            await agent.handle(later)
            later.reply.assert_not_awaited()
            later.add_reaction.assert_awaited_once_with('🪫')
            assert f'Mention 8/{later.id} not answered, told why: social cooldown' in caplog.messages
        finally:
            await fri.close()
    asyncio.run(scenario())


@pytest.mark.parametrize('current_request', ['show a random sfw image featuring hatsune miku',
    'add a stopwatch command', 'save a draft called weekend plan', 'can you make a stopwatch command',
    'please add a command that flips a coin', 'can you please save a draft called weekend plan',
    'organize a game night tomorrow at 7pm'])
@pytest.mark.parametrize('has_surrounding', [False, True])
def test_configured_complete_requests_keep_existing_capabilities(monkeypatch, tmp_path, current_request, has_surrounding):
    async def scenario():
        fri, agent, _, _, _, message, _, _ = environment(monkeypatch, tmp_path, channel_id=1)
        if has_surrounding:
            message('an unrelated conversation', user=30, age=20)
        event = message('<@99> '+current_request)
        draft = 'Add a stopwatch command for the server.' if not current_request.startswith('show') else None
        fri.chat_once.return_value = ChatResult(status='completed', reply='here’s the draft' if draft else 'checking that', draft=draft)
        try:
            with patch('fri.fri_agent.asyncio.sleep', new=AsyncMock()):
                await agent.handle(event)
            context = fri.chat_once.await_args.args[1]
            assert not context['invited_context']
            assert {'work_save', 'plan_prepare'} <= set(context['actions']) and context['requests_enabled']
            if current_request.startswith('show'):
                assert 'image_search' in context['actions']
            if draft:
                assert event.reply.await_args.kwargs['view'] is not None
        finally:
            await fri.close()
    asyncio.run(scenario())


@pytest.mark.parametrize('mode', ['optout', 'several', 'reference', 'old'])
def test_context_images_keep_privacy_age_and_reference_limits(monkeypatch, tmp_path, mode):
    async def scenario():
        fri, agent, store, _, channel, message, _, _ = environment(monkeypatch, tmp_path)
        meme = message('caption is not proof of image contents', user=30,
            age=3*86400 if mode == 'reference' else 6*3600+60 if mode == 'old' else 60,
            attachments=[attachment(channel.id)])
        if mode == 'optout':
            store.personal_control('30', 'disable')
        elif mode == 'several':
            second = message('a second image', user=40, age=30, attachments=[attachment(channel.id)])
        event = message('<@99> you support the protests in france')
        if mode == 'reference':
            event.reference = SimpleNamespace(message_id=meme.id, channel_id=channel.id)
        loader = AsyncMock(return_value='data:image/png;base64,aGVsbG8=')
        monkeypatch.setattr('fri.fri_images.load_image', loader)
        try:
            await agent.handle(event)
            context = fri.chat_once.await_args.args[1]
            assert len(context.get('images', [])) == {'several': 2, 'reference': 1}.get(mode, 0)
            assert 'ambiguous_context_images' not in context
            if mode == 'reference':
                assert context['image_provenance']['user_id'] == '30' and not context.get('inspected_images')
            elif mode == 'several':  # Newest first, each image with its own post and author.
                assert [(row['images'], row['source']['id'], row['source']['user_id']) for row in context['inspected_images']] == [
                    ([1], str(second.id), '40'), ([2], str(meme.id), '30')]
                assert context.get('image_provenance') is None
            else:
                assert not context['invited_context']
            event.reply.assert_awaited_once()
        finally:
            await fri.close()
    asyncio.run(scenario())


def test_public_research_and_later_sources_work_without_exporting_surroundings(monkeypatch, tmp_path):
    async def scenario():
        fri, agent, _, _, _, message, calls, _ = environment(monkeypatch, tmp_path)
        message('a private member detail must not become a search', user=30, age=60)
        question = 'what is the current Python release?'
        event = message('<@99> '+question)
        receipt = {'kind': 'web_search', 'query': question, 'answer': 'public evidence',
            'sources': ['https://www.python.org/downloads/'], 'checked_at': dt.datetime.now(dt.timezone.utc).isoformat()}
        lookup = AsyncMock(return_value=(receipt, {}, 'completed'))
        monkeypatch.setattr('fri.fri_actions.lookup', lookup)
        fri.chat_once.side_effect = [ChatResult(status='completed', action={'kind': 'web_search', 'query': question}),
                                    ChatResult(status='completed', reply='public evidence'),
                                    ChatResult(status='completed', action={'kind': 'web_sources', 'query': ''}),
                                    ChatResult(status='completed', reply='here’s the source')]
        try:
            await agent.handle(event)
            lookup.assert_awaited_once()
            assert lookup.await_args.args[1] == question
            assert sum(path == '/chat/research/start' for path, _ in calls) == 1
            sources = message('<@99> sources?')
            await agent.handle(sources)
            sources.reply.assert_awaited_once()
            assert 'https://www.python.org/downloads/' in sources.reply.await_args.args[0]
            assert 'web_sources' in fri.chat_once.await_args_list[2].args[1]['actions']
            assert lookup.await_count == 1
        finally:
            await fri.close()
    asyncio.run(scenario())


@pytest.mark.parametrize('response_kind', ['react', 'quiet'])
def test_provider_response_has_text_only_schema_and_honest_fallback(response_kind):
    async def scenario():
        captured = []
        def transport(request):
            payload = json.loads(request.content)
            captured.append(payload)
            reply = {'response_kind': response_kind, 'reaction': '👍' if response_kind == 'react' else None,
                     'reply': '', 'request_draft': None, 'notes': [], 'allow_closing': False}
            return httpx.Response(200, text='data: '+json.dumps(response_event(content=json.dumps(reply)))+'\n\n')
        chat = Chat(SimpleNamespace(access_token=lambda: 'fictional'), httpx.MockTransport(transport))
        result = await chat.respond('what do you think?', {**CONTEXT, 'force_text_reply': True})
        assert result.status == 'completed' and result.response_kind == 'reply' and result.reply
        schema = captured[0]['text']['format']['schema']
        assert schema['properties']['response_kind']['enum'] == ['reply']
        options = json.loads(captured[0]['input'][-1]['content'])['response_options']
        assert options == {'quiet': False, 'reactions': []}
    asyncio.run(scenario())


@pytest.mark.parametrize('channel_id', [1, 8])
def test_current_message_secrets_are_redacted_before_real_provider_request(monkeypatch, tmp_path, channel_id):
    async def scenario():
        fri, agent, _, _, _, message, _, _ = environment(monkeypatch, tmp_path, channel_id=channel_id)
        captured = []
        canary = 'sk-SYNTHETICREVIEWKEY123456789'
        def transport(request):
            captured.append(json.loads(request.content))
            reply = {'response_kind': 'reply', 'reaction': None, 'reply': 'check the key locally',
                     'request_draft': None, 'notes': [], 'allow_closing': False}
            return httpx.Response(200, text='data: '+json.dumps(response_event(content=json.dumps(reply)))+'\n\n')
        chat = Chat(SimpleNamespace(access_token=lambda: 'fictional'), httpx.MockTransport(transport))
        fri.chat_once.side_effect = chat.respond
        event = message('<@99> why is '+canary+' rejected?')
        try:
            with patch('fri.fri_agent.asyncio.sleep', new=AsyncMock()):
                await agent.handle(event)
            assert len(captured) == 1 and canary not in json.dumps(captured)
            assert '[REDACTED]' in json.dumps(captured)
            event.reply.assert_awaited_once()
        finally:
            await fri.close()
    asyncio.run(scenario())


@pytest.mark.parametrize('change', ['none', 'privacy', 'source', 'permission'])
def test_on_demand_meme_read_checks_sources_before_reply_and_prevents_persistence(monkeypatch, tmp_path, change):
    async def scenario():
        fri, agent, store, _, channel, message, calls, rows = environment(monkeypatch, tmp_path, channel_id=1)
        meme = message('another member caption', user=30, age=60, attachments=[attachment(1)])
        event = message('<@99> what do you think of that meme?')
        contexts = []
        async def respond(_, context):
            contexts.append(context)
            if len(contexts) == 1:
                assert not context['invited_context'] and not context.get('images')
                assert 'work_save' in context['actions']
                return ChatResult(status='completed', action={'kind': 'read_recent', 'channel_id': '1', 'window': 'recent'})
            assert context['images'] and context['inspected_images'][0]['source']['user_id'] == '30'
            assert not {'work_save', 'prepare_post', 'preview_voice', 'reminder_prepare', 'plan_prepare', 'image_search'} & set(context['actions'])
            if change == 'privacy':
                store.personal_control('30', 'disable')
            elif change == 'source':
                changed = copy.copy(meme)
                changed.attachments = []
                rows[meme.id] = changed
            elif change == 'permission':
                channel.permissions_for = lambda _: discord.Permissions.none()
            return ChatResult(status='completed', reply='checked that image', draft='Save a derived third-party feature request.')
        fri.chat_once.side_effect = respond
        monkeypatch.setattr('fri.fri_images.load_image', AsyncMock(return_value='data:image/png;base64,aGVsbG8='))
        try:
            with patch('fri.fri_agent.asyncio.sleep', new=AsyncMock()):
                await agent.handle(event)
            assert len(contexts) == 2
            if change == 'none':
                event.reply.assert_awaited_once()
                assert event.reply.await_args.kwargs['view'] is None
                assert 'another member caption' not in str(store.chat_context('123', 'public:1', '20'))
            else:  # Never the reply; a fixed notice only while Fri can still answer there.
                assert [item.args for item in event.reply.await_args_list] == (
                    [] if change == 'permission' else [(CONTEXT_CHANGED,)])
                assert not any(path == '/chat/turn' for path, _ in calls)
        finally:
            await fri.close()
    asyncio.run(scenario())


@pytest.mark.parametrize('prefix', ['fri', '<@99>'])
@pytest.mark.parametrize('utility,expected,user', [
    ('controls', 'music controls:', 20),
    ('what do you remember about me?', 'memory’s on', 20),
    ('forget me', 'erased our saved chats', 20),
    ('what do u remember abt me', 'memory’s on', 20), ('forget about me pls', 'erased our saved chats', 20),
    ('show usage', 'nothing recorded', 10),
])
def test_configured_local_utilities_keep_addressing_parity_during_cooldown(monkeypatch, tmp_path, prefix, utility, expected, user):
    async def scenario():
        fri, _, _, controller, _, message, calls, _ = environment(monkeypatch, tmp_path, channel_id=1)
        for _ in range(controller.state()['config']['public_turns']+1):
            controller.admit(str(user), 'public', '123')
        event = message(prefix+' '+utility, user=user)
        try:
            with patch('fri.fri_agent.asyncio.sleep', new=AsyncMock()):
                await fri.on_message(event)
            event.reply.assert_awaited_once()
            assert expected in event.reply.await_args.args[0].lower()
            fri.chat_once.assert_not_awaited()
            paths = [path for path, _ in calls]
            assert not {'/chat/mentions/admit', '/agent/admit'} & set(paths)
            assert ('/chat/operations/admit' in paths) == (utility == 'controls')
        finally:
            await fri.close()
    asyncio.run(scenario())


@pytest.mark.parametrize('prefix', ['fri', '<@99>'])
@pytest.mark.parametrize('cancel', [False, True])
def test_configured_accepted_followups_keep_addressing_parity_during_cooldown(monkeypatch, tmp_path, prefix, cancel):
    async def scenario():
        fri, _, store, controller, _, message, calls, _ = environment(monkeypatch, tmp_path, channel_id=1)
        question = 'what is the current Python release?'
        original = message(question, age=60)
        body = origin(goal='web', text=question)
        body['source'].update(id=str(original.id), display_name=original.author.display_name)
        arm(store, body, topic=question)
        for _ in range(controller.state()['config']['public_turns']+1):
            controller.admit('20', 'public', '123')
        event = message(prefix+(' never mind' if cancel else ' the stable one'))
        receipt = {'kind': 'web_search', 'query': question, 'answer': 'Public facts only.',
            'sources': ['https://www.python.org/downloads/'], 'checked_at': dt.datetime.now(dt.timezone.utc).isoformat()}
        lookup = AsyncMock(return_value=(receipt, {}, 'completed'))
        monkeypatch.setattr('fri.fri_actions.lookup', lookup)
        if not cancel:
            fri.chat_once.side_effect = [ChatResult(status='completed', action={'kind': 'web_search', 'query': question}),
                                        ChatResult(status='completed', reply='Public facts only.')]
        try:
            with patch('fri.fri_agent.asyncio.sleep', new=AsyncMock()):
                await fri.on_message(event)
            event.reply.assert_awaited_once()
            paths = [path for path, _ in calls]
            assert not {'/chat/mentions/admit', '/agent/admit'} & set(paths)
            assert store.chat_context('123', 'public:1', '20')['pending'] is None
            if cancel:
                assert 'dropped that pending' in event.reply.await_args.args[0]
                fri.chat_once.assert_not_awaited()
                lookup.assert_not_awaited()
            else:
                assert paths.count('/chat/operations/admit') == 1
                assert set(fri.chat_once.await_args_list[0].args[1]['actions']) == {'web_search'}
                lookup.assert_awaited_once()
                assert lookup.await_args.args[1] == question
                assert store.chat_context('123', 'public:1', '20')['web_research']
        finally:
            await fri.close()
    asyncio.run(scenario())


@pytest.mark.parametrize('channel_id,optout,refine', [(1, False, False), (8, False, False), (1, True, False), (8, True, False), (1, False, True), (8, False, True), (1, False, 'invalid'), (8, False, 'invalid')])
def test_supported_web_answer_is_the_message_sent(monkeypatch, tmp_path, channel_id, optout, refine):
    from fri.fri_web import attributed
    async def scenario():
        fri, _, _, _, _, message, _, _ = environment(monkeypatch, tmp_path, channel_id=channel_id)
        event, url = message('<@99> Python release' + (' no links' if optout else '')), 'https://www.python.org/downloads/'
        value = {'kind': 'web_search', 'answer': 'A supported answer.',
                 'sources': ['https://example.org/decoy', url], 'checked_at': '2026-12-06T12:00:00+00:00'}
        first = attributed(value, value['answer'], [url])
        newer = {**value, 'answer': 'Refined answer.', 'sources': ['https://example.org/new']}
        second = attributed(newer, newer['answer'], [] if refine == 'invalid' else newer['sources'])
        lookup = AsyncMock(side_effect=[(first, {}, 'completed'), (second, {}, 'completed')])
        monkeypatch.setattr('fri.fri_actions.lookup', lookup)
        replies = [ChatResult(status='completed', action={'kind': 'web_search', 'query': 'Python release'})]
        replies += [ChatResult(status='completed', action={'kind': 'web_refine', 'query': ''})] if refine else []
        fri.chat_once.side_effect = replies + [ChatResult(status='completed', reply='Invented detail.')]
        try:
            with patch('fri.fri_agent.asyncio.sleep', new=AsyncMock()):
                await fri.on_message(event)
            event.reply.assert_awaited_once()
            sent = event.reply.await_args.args[0]
            expected = 'Refined answer. [source](<https://example.org/new>)' if refine else f'A supported answer. [source](<{url}>)'
            assert sent == ('Invented detail.' if optout or refine == 'invalid' else expected)
        finally:
            await fri.close()
    asyncio.run(scenario())


def test_gene_commands_are_never_fri_turns(monkeypatch, tmp_path):
    import time

    async def scenario():
        fri, agent, store, _, _, message, calls, rows = environment(monkeypatch, tmp_path, channel_id=1)
        agent.active[(1, 20)] = time.time() + 300
        try:
            with patch('fri.fri_agent.asyncio.sleep', new=AsyncMock()):
                for text in ('!play join us for a bite', '!stop', '  !skip'):
                    command = message(text)
                    await agent.handle(command)
                    assert not command.reply.await_count
                    assert any(r['id'] == str(command.id) for r in agent.recent[1])
                    assert str(command.id) in agent.direct
                assert not fri.chat_once.await_count
                follow_up = message('play join us for a bite')
                await agent.handle(follow_up)
                assert fri.chat_once.await_count == 1
        finally:
            await fri.close()
    asyncio.run(scenario())
