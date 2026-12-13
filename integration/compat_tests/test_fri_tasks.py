# ruff: noqa: F811
"""Scheduled tasks at wake time: every check holds before a word goes out, nothing is sent twice, nothing crosses DM and channel."""

import asyncio
import hashlib
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import discord
import pytest

from compat_tests.test_fri_social import DM, PUBLIC, UNTOUCHED, api, future, source  # noqa: F401
from fri import fri_memory_panel as panel
from fri.fri_errors import HELD, ControllerRejected
from fri.fri_social import deliver_task
from fri.state.fri_social_store import Social

TEXT = 'check the weather in Paris'


def posts(*items):
    async def history(limit=None):
        for item in items:
            yield item
    return history


def scheduled(api, kind, *, public=False, body=TEXT, text=TEXT):
    client, _ = api
    scope = PUBLIC if public else DM
    row = Social(client.app.state.store).task_schedule(scope, source(5, public=public), 0, kind, body, future(), 'UTC',
                                                        source_digest=hashlib.sha256(text.encode()).hexdigest(), request_text=body)
    with client.app.state.store.connection() as db:
        db.execute('UPDATE fri_tasks SET due=? WHERE id=?', (time.time()-1, row['id']))
    return row


def world(api, tmp_path, *, public=False, text=TEXT, run=None, latest=()):
    """Fri's side of a wake: the member's conversation as Discord has it, and a model that answers from `run`."""
    _, call = api
    me, member = SimpleNamespace(id=50), SimpleNamespace(id=10)
    original = SimpleNamespace(author=member, webhook_id=None, content=text)
    guild = SimpleNamespace(id=123, me=me)
    channel = Mock(spec=discord.TextChannel if public else discord.DMChannel, id=456 if public else 999,
                   history=posts(*latest), fetch_message=AsyncMock(return_value=original))
    if public:
        channel.guild, channel.parent_id = guild, None
        channel.permissions_for = lambda who: SimpleNamespace(view_channel=True, read_message_history=True, send_messages=True)
    else:
        channel.recipient = member
    default = ({'tool': 'done', 'query': '', 'reply': 'sure, here is the thing'}, {}, 'completed')
    agent = SimpleNamespace(config={'enabled': True, 'support_dms': True, 'summary_model': 'm', 'summary_effort': 'low'},
                            state={'web_search_enabled': True}, member=AsyncMock(return_value=member), allowed=lambda _: True,
                            run=AsyncMock(side_effect=run or [default]), profile=AsyncMock(return_value={'enabled': True, 'revision': 0, 'removed_at_discord': 0}), **UNTOUCHED)
    fri = SimpleNamespace(api=call, data=tmp_path, guild_id=123, user=me, agent=agent,
                          fetch_channel=AsyncMock(return_value=channel))
    return fri, agent, channel, original


def state_of(api, item):
    client, _ = api
    with client.app.state.store.connection() as db:
        return db.execute('SELECT state,message_id,body FROM fri_tasks WHERE id=?', (item,)).fetchone()


@pytest.fixture
def sender(monkeypatch):
    sent = AsyncMock(return_value={'id': '987'})
    monkeypatch.setattr('fri.fri_social.send_once', sent)
    return sent


def test_a_dm_reminder_goes_with_no_model_and_no_mentions(api, tmp_path, sender):
    async def scenario():
        row = scheduled(api, 'remind', body='update the mods')
        fri, agent, *_ = world(api, tmp_path)
        await deliver_task(fri)
        await deliver_task(fri)  # Nothing is left to claim.
        assert sender.await_count == 1 and not agent.run.await_count
        post, kwargs = sender.await_args.args[1], sender.await_args.kwargs
        assert post['target_id'] == '999' and post['body'].startswith('Reminder\nScheduled for <t:')
        assert kwargs['embed']['description'] == 'update the mods' and not kwargs['users']
        assert tuple(state_of(api, row['id'])) == ('sent', '987', 'update the mods')
        assert not list((tmp_path/'task-receipts').glob('*.json'))
    asyncio.run(scenario())


def test_a_channel_reminder_pings_only_its_member_in_its_own_channel(api, tmp_path, sender):
    async def scenario():
        row = scheduled(api, 'remind', public=True, body='<@123456789012345678> stand up')
        fri, _, channel, _ = world(api, tmp_path, public=True)
        await deliver_task(fri)
        post, kwargs = sender.await_args.args[1], sender.await_args.kwargs
        assert post['target_id'] == '456' and kwargs['users'] == ('10',) and kwargs['embed'] is None
        assert post['body'].startswith('<@10> reminder (<t:') and '<@123456789012345678>' not in post['body']
        assert state_of(api, row['id'])['state'] == 'sent'
    asyncio.run(scenario())


@pytest.mark.parametrize('change', ['gone', 'edited', 'other_dm', 'left', 'erased'])
def test_nothing_goes_out_once_what_scheduled_it_no_longer_holds(api, tmp_path, sender, change):
    async def scenario():
        row = scheduled(api, 'remind', body='update the mods')
        fri, agent, channel, original = world(api, tmp_path)
        if change == 'gone':
            channel.fetch_message.side_effect = discord.NotFound(SimpleNamespace(status=404, reason='gone'), 'gone')
        if change == 'edited':
            original.content = 'something else'
        if change == 'other_dm':
            channel.recipient = SimpleNamespace(id=11)
        if change == 'left':
            agent.member.return_value = None
        if change == 'erased':
            async def forgotten(*args, **kwargs):  # A "forget me" taken after the claim, while it is checked.
                agent.erased = {'10': 1}
                return SimpleNamespace(id=10)
            agent.member.side_effect = forgotten
        await deliver_task(fri)
        assert not sender.await_count
        assert state_of(api, row['id'])['state'] == 'cancelled'
    asyncio.run(scenario())


def test_a_held_task_is_put_back_unsent_with_nothing_recorded(api, tmp_path, sender):
    async def scenario():
        scheduled(api, 'remind')  # The controller itself puts a held one back (its own tests).
        fri, *_ = world(api, tmp_path)
        real = fri.api

        async def hold(method, path, body=None):
            if path.endswith('/sending'):
                raise _held()
            return await real(method, path, body)
        fri.api = hold
        await deliver_task(fri)
        assert not sender.await_count and not list((tmp_path/'task-receipts').glob('*.json'))
    asyncio.run(scenario())


def _held():
    exc = ControllerRejected('held')
    exc.status = HELD
    return exc


def test_an_agent_task_reads_at_most_twice_then_answers_in_its_own_channel(api, tmp_path, sender, monkeypatch):
    async def scenario():
        row = scheduled(api, 'agent_task', public=True)
        steps = [({'tool': 'web_search', 'query': 'weather in Paris', 'reply': ''}, {}, 'completed'),
                 ({'tool': 'read_recent', 'query': '', 'reply': ''}, {}, 'completed'),
                 ({'tool': 'web_search', 'query': 'weather in Paris', 'reply': ''}, {}, 'completed')]  # A third read: never run.
        lookups = []

        class Search:
            def __init__(self, *args):
                pass

            async def lookup_public(self, query):
                lookups.append(query)
                return {'answer': 'rain', 'sources': ['https://example.com/x']}, 'completed'
        monkeypatch.setattr('fri.fri_actions.Actions', Search)
        latest = [SimpleNamespace(id=900, author=SimpleNamespace(id=7, bot=False, display_name='Bob'), webhook_id=None, content='hi')]
        fri, agent, channel, original = world(api, tmp_path, public=True, run=steps, latest=latest)
        channel.fetch_message.side_effect = lambda mid: latest[0] if mid == 900 else original
        await deliver_task(fri)
        assert agent.run.await_count == 3 and lookups == ['weather in Paris'] and not sender.await_count
        assert state_of(api, row['id'])['state'] == 'failed'  # No reply to send is a failure, never a guess.
        agent.run.side_effect = [steps[0], steps[1], ({'tool': 'done', 'query': '', 'reply': 'rain, @everyone. https://example.com/x'}, {}, 'completed')]
        agent.run.reset_mock()
        scheduled(api, 'agent_task', public=True, body=TEXT + ' ')
        await deliver_task(fri)
        data = [call.args[2] for call in agent.run.await_args_list]
        assert [d['reads_left'] for d in data] == [2, 1, 0] and data[2]['found'][1]['read_recent'] == [{'name': 'Bob', 'text': 'hi'}]
        body = sender.await_args.args[1]['body']
        assert body.startswith('<@10> rain') and '@everyone' not in body and sender.await_args.kwargs['users'] == ('10',)
    asyncio.run(scenario())


def test_an_agent_task_never_reads_a_dm_or_a_private_query_and_is_cancelled_if_erased_mid_wake(api, tmp_path, sender):
    async def scenario():
        scheduled(api, 'agent_task')
        fri, agent, channel, _ = world(api, tmp_path, run=[
            ({'tool': 'read_recent', 'query': '', 'reply': ''}, {}, 'completed'),
            ({'tool': 'web_search', 'query': 'not in the task text', 'reply': ''}, {}, 'completed'),
            ({'tool': 'done', 'query': '', 'reply': 'nothing found'}, {}, 'completed')])
        await deliver_task(fri)
        assert [d.args[2]['found'] for d in agent.run.await_args_list][-1] == [{'refused': 'read_recent'}, {'refused': 'web_search'}]
        assert sender.await_args.args[1]['body'] == 'nothing found' and sender.await_args.kwargs['users'] == ()
        scheduled(api, 'agent_task', body=TEXT + ' ')
        fri, agent, *_ = world(api, tmp_path)

        async def forget(*args, **kwargs):
            agent.erased = {'10': 1}
            return ({'tool': 'done', 'query': '', 'reply': 'too late'}, {}, 'completed')
        agent.run.side_effect = forget
        sender.reset_mock()
        await deliver_task(fri)
        assert not sender.await_count  # The recheck after the model saw the erasure: discarded.
    asyncio.run(scenario())


def test_a_checkin_stays_quiet_after_fris_own_post_and_otherwise_sends_one_line_with_no_pings(api, tmp_path, sender):
    async def scenario():
        row = scheduled(api, 'checkin', public=True, body='how did the raid go')
        mine = SimpleNamespace(author=SimpleNamespace(id=50))
        fri, agent, *_ = world(api, tmp_path, public=True, text=TEXT, latest=[mine])
        await deliver_task(fri)
        assert not agent.run.await_count and not sender.await_count  # No model call, nothing sent.
        assert state_of(api, row['id'])['state'] == 'suppressed' and state_of(api, row['id'])['body'] == ''
    asyncio.run(scenario())


@pytest.mark.parametrize('own,reference,state', [(True, 'asked', 'sent'), (True, '1', 'suppressed'), (True, None, 'suppressed'), (False, None, 'sent')])
def test_a_checkin_only_counts_fris_last_post_unless_it_answered_the_ask(api, tmp_path, sender, own, reference, state):
    async def scenario():
        row = scheduled(api, 'checkin', public=True, body='how did the raid go')
        last = SimpleNamespace(author=SimpleNamespace(id=50 if own else 7),
                               reference=SimpleNamespace(message_id=int(row['source_id'] if reference == 'asked' else reference)) if reference else None)
        fri, agent, *_ = world(api, tmp_path, public=True, latest=[last])
        await deliver_task(fri)
        assert state_of(api, row['id'])['state'] == state and bool(sender.await_count) == (state == 'sent')
    asyncio.run(scenario())


def test_a_dm_checkin_never_reads_history_and_goes(api, tmp_path, sender):
    async def scenario():
        row = scheduled(api, 'checkin', body='how did the raid go')
        fri, agent, channel, _ = world(api, tmp_path)
        channel.history = Mock(side_effect=AssertionError('a DM check-in reads no history'))
        await deliver_task(fri)
        assert sender.await_count == 1 and state_of(api, row['id'])['state'] == 'sent'
    asyncio.run(scenario())


def test_a_checkin_goes_once_with_mentions_disabled(api, tmp_path, sender):
    async def scenario():
        row = scheduled(api, 'checkin', public=True, body='how did the raid go')
        other = SimpleNamespace(author=SimpleNamespace(id=7))
        fri, agent, *_ = world(api, tmp_path, public=True, latest=[other], run=[
            ({'tool': 'done', 'query': '', 'reply': 'so did the raid go ok <@123456789012345678> @here'}, {}, 'completed')])
        await deliver_task(fri)
        assert sender.await_count == 1 and agent.run.await_count == 1 and sender.await_args.kwargs['users'] == ()
        assert '@here' not in sender.await_args.args[1]['body'] and '<@123456789012345678>' not in sender.await_args.args[1]['body']
        assert state_of(api, row['id'])['state'] == 'sent'
    asyncio.run(scenario())


def test_my_memory_lists_tasks_and_cancels_one_from_the_select(api):
    async def scenario():
        client, call = api
        row = scheduled(api, 'remind', body='update the mods')
        cog = SimpleNamespace(user=SimpleNamespace(id=99), profiles=False, capabilities=(), guild_id=123, workshop_id=456,
                              agent=SimpleNamespace(member=AsyncMock(return_value=True), revision=AsyncMock(return_value=0),
                                                    forget=Mock(), erased={}), api=call)
        click = SimpleNamespace(user=SimpleNamespace(id=10), channel_id=999, guild_id=None, message=SimpleNamespace(author=cog.user),
                                response=SimpleNamespace(is_done=lambda: False))
        scope = {**DM}
        with __import__('unittest.mock').mock.patch('fri.fri_panel.reply', new=AsyncMock()) as reply:
            await panel.show(cog, click, scope)
            embed, view = reply.await_args.kwargs['embed'], reply.await_args.kwargs['view']
            assert '**Scheduled tasks & check-ins**' in embed.description and 'update the mods' in embed.description
            select = next(item for item in view.children if getattr(item, 'placeholder', '') == 'Cancel a scheduled task or check-in')
            assert [o.value for o in select.options] == [row['id']] and select.custom_id.startswith('fri:memory:cancel_task:')
            assert panel.COMPONENT.fullmatch(select.custom_id)
            select._values = [row['id']]
            click.data = {}
            interaction = SimpleNamespace(**{**vars(click), 'id': int(source(9, interaction=True).id)})
            with __import__('unittest.mock').mock.patch.object(panel, 'discord_source', return_value=source(9, interaction=True)):
                await select.callback(interaction)
            assert 'Cancelled it.' in reply.await_args.kwargs['embed'].description
        assert Social(client.app.state.store).task_list(DM)['items'] == []
    asyncio.run(scenario())


def test_an_agent_task_whose_read_post_was_edited_or_erased_meanwhile_is_cancelled_unsent(api, tmp_path, sender):
    async def scenario():
        for change in ('edited', 'erased'):
            row = scheduled(api, 'agent_task', public=True, body=TEXT + ' ' * (change == 'erased'))
            latest = [SimpleNamespace(id=900, author=SimpleNamespace(id=7, bot=False, display_name='Bob'), webhook_id=None, content='hi')]
            fri, agent, channel, original = world(api, tmp_path, public=True, latest=latest)
            channel.fetch_message.side_effect = lambda mid: latest[0] if mid == 900 else original

            async def run(*args, **kwargs):
                if args[2]['reads_left'] == 2:
                    return {'tool': 'read_recent', 'query': '', 'reply': ''}, {}, 'completed'
                if change == 'edited':
                    latest[0].content = 'edited'  # Bob edits what it read, then asks for the reply.
                else:
                    agent.erased = {'7': 1}  # Or Bob forgets himself.
                return {'tool': 'done', 'query': '', 'reply': 'bob said hi'}, {}, 'completed'
            agent.run.side_effect = run
            await deliver_task(fri)
            assert not sender.await_count and tuple(state_of(api, row['id'])) == ('cancelled', '', '')
    asyncio.run(scenario())


def test_the_controller_is_asked_before_a_provider_and_a_closed_record_claims_nothing(api, tmp_path, sender):
    async def scenario():
        row = scheduled(api, 'agent_task')
        fri, agent, *_ = world(api, tmp_path)
        real = fri.api
        for status in (HELD, 400):  # Held back, or settled by the controller itself: no model call, nothing recorded.
            async def refuse(method, path, body=None):
                if path.endswith('/ready'):
                    raise ControllerRejected('no', status=status)
                return await real(method, path, body)
            fri.api = refuse
            await deliver_task(fri)
            assert not agent.run.await_count and not sender.await_count and not list((tmp_path/'task-receipts').glob('*.json'))
            with state_store(api) as db:
                db.execute("UPDATE fri_tasks SET state='scheduled',lease='' WHERE id=?", (row['id'],))
        fri.api = real
        agent.saved_turns = SimpleNamespace(closed=lambda: True)
        await deliver_task(fri)
        assert state_of(api, row['id'])['state'] == 'scheduled' and not agent.run.await_count  # Never claimed.
    asyncio.run(scenario())


def state_store(api):
    return api[0].app.state.store.connection()


def test_a_deleted_channel_or_an_edit_while_composing_cancels_and_wipes_instead_of_failing(api, tmp_path, sender):
    async def scenario():
        gone = discord.NotFound(SimpleNamespace(status=404, reason='gone'), 'gone')
        row = scheduled(api, 'remind', public=True, body='update the mods')
        fri, _, channel, _ = world(api, tmp_path, public=True)
        fri.fetch_channel.side_effect = gone
        await deliver_task(fri)
        assert not sender.await_count and tuple(state_of(api, row['id'])) == ('cancelled', '', '')
        row = scheduled(api, 'agent_task', public=True)
        fri, agent, channel, original = world(api, tmp_path, public=True)

        async def fails(*args, **kwargs):  # The model fails while the member edits the message that scheduled it.
            original.content = 'something else'
            return {}, {}, 'failed'
        agent.run.side_effect = fails
        await deliver_task(fri)
        assert not sender.await_count and tuple(state_of(api, row['id'])) == ('cancelled', '', '')
    asyncio.run(scenario())


def test_a_send_the_controller_refuses_or_a_finish_after_an_erasure_never_crashes_or_strands_a_receipt(api, tmp_path, sender):
    async def scenario():
        row = scheduled(api, 'remind', body='update the mods')
        fri, *_ = world(api, tmp_path)
        real = fri.api

        async def refuse(method, path, body=None):
            if path.endswith('/sending'):
                raise ControllerRejected('cancelled meanwhile', status=400)
            return await real(method, path, body)
        fri.api = refuse
        await deliver_task(fri)  # Nothing sent, nothing recorded as failed.
        assert not sender.await_count and not list((tmp_path/'task-receipts').glob('*.json')) and state_of(api, row['id'])['state'] == 'claimed'
        with state_store(api) as db:
            db.execute("UPDATE fri_tasks SET state='scheduled',lease='' WHERE id=?", (row['id'],))

        async def erased(method, path, body=None):
            if path.endswith('/finish'):
                raise ControllerRejected('erased meanwhile', status=404)
            return await real(method, path, body)
        fri.api = erased
        await deliver_task(fri)
        assert sender.await_count == 1 and not list((tmp_path/'task-receipts').glob('*.json'))
    asyncio.run(scenario())


def test_my_memory_lists_no_task_while_withdrawals_cannot_be_read_and_skips_one_gone_before_it_shows(api):
    async def scenario():
        client, call = api
        row = scheduled(api, 'remind', body='update the mods')
        turns = SimpleNamespace(closed=lambda: True, withholding=lambda: False, marked={}, generation=0, screen=lambda _, state, *args: state)
        cog = SimpleNamespace(user=SimpleNamespace(id=99), profiles=False, capabilities=(), guild_id=123, workshop_id=456,
                              agent=SimpleNamespace(member=AsyncMock(return_value=True), revision=AsyncMock(return_value=0),
                                                    forget=Mock(), erased={}, saved_turns=turns), api=call)
        click = SimpleNamespace(user=SimpleNamespace(id=10), channel_id=999, guild_id=None, message=SimpleNamespace(author=cog.user),
                                response=SimpleNamespace(is_done=lambda: False))
        with __import__('unittest.mock').mock.patch('fri.fri_panel.reply', new=AsyncMock()) as reply:
            await panel.show(cog, click, {**DM})
            assert 'update the mods' not in reply.await_args.kwargs['embed'].description  # Fail closed.
            turns.closed = lambda: False
            await panel.show(cog, click, {**DM})
            still = reply.await_args.kwargs['still']
            assert 'update the mods' in reply.await_args.kwargs['embed'].description and await still()
            with client.app.state.store.connection() as db:  # Another member's erasure wipes it meanwhile.
                db.execute("UPDATE fri_tasks SET state='cancelled',body='' WHERE id=?", (row['id'],))
            assert not await still()
    asyncio.run(scenario())


def read_world(api, tmp_path, run, **profile):
    """A public agent task whose first step reads Bob's post (900, 2015 on the snowflake clock), and the pieces to change under it."""
    latest = [SimpleNamespace(id=900, author=SimpleNamespace(id=7, bot=False, display_name='Bob'), webhook_id=None, content='hi')]
    fri, agent, channel, original = world(api, tmp_path, public=True, run=run, latest=latest)
    agent.profile.return_value = {'enabled': True, 'revision': 0, 'removed_at_discord': 0, **profile}
    channel.fetch_message.side_effect = lambda mid: latest[0] if mid == 900 else original
    return fri, agent, channel, latest


READ = ({'tool': 'read_recent', 'query': '', 'reply': ''}, {}, 'completed')
DONE = ({'tool': 'done', 'query': '', 'reply': 'bob said hi'}, {}, 'completed')


def test_a_second_read_recent_is_refused_and_cannot_overwrite_what_the_first_checks_stand_on(api, tmp_path, sender):
    async def scenario():
        row = scheduled(api, 'agent_task', public=True)

        async def run(*args, **kwargs):
            if args[2]['reads_left'] == 1:
                agent.profile.return_value['revision'] = 1  # Bob's memory moved after the first read; a second read would re-record it.
            return {2: READ, 1: READ, 0: DONE}[args[2]['reads_left']]
        fri, agent, _, _ = read_world(api, tmp_path, run)
        await deliver_task(fri)
        assert agent.run.await_args_list[2].args[2]['found'][1] == {'refused': 'read_recent'}
        assert not sender.await_count and tuple(state_of(api, row['id'])) == ('cancelled', '', '')
    asyncio.run(scenario())


def test_read_recent_leaves_out_a_post_from_before_the_member_removed_their_memory(api, tmp_path, sender):
    async def scenario():
        scheduled(api, 'agent_task', public=True)
        fri, agent, _, _ = read_world(api, tmp_path, [READ, DONE], removed_at_discord=time.time())  # Enabled again, but 900 predates it.
        await deliver_task(fri)
        assert agent.run.await_args_list[1].args[2]['found'] == [{'read_recent': []}] and sender.await_count
    asyncio.run(scenario())


def test_an_erasure_landing_while_the_read_posts_are_rechecked_stops_the_task_before_sending(api, tmp_path, sender):
    async def scenario():
        row = scheduled(api, 'agent_task', public=True)
        fri, agent, channel, latest = read_world(api, tmp_path, [READ, DONE])
        original, paths, real = channel.fetch_message.side_effect, [], fri.api

        async def recorded(method, path, body=None):
            paths.append(path)
            return await real(method, path, body)

        def fetch(mid):
            if mid == 900 and agent.run.await_count == 2:  # The final recheck of what was read: Bob erases himself meanwhile.
                agent.erased = {'7': 1}
            return original(mid)
        fri.api, channel.fetch_message.side_effect = recorded, fetch
        await deliver_task(fri)
        assert not sender.await_count and not any(path.endswith('/sending') for path in paths)
        assert tuple(state_of(api, row['id'])) == ('cancelled', '', '')
    asyncio.run(scenario())


def test_my_memory_hides_summary_drawn_tasks_while_summaries_cannot_be_shown_or_a_withdrawal_is_pending(api):
    async def scenario():
        _, call = api
        scheduled(api, 'remind', body='from my summary')
        scheduled(api, 'remind', body='plain one')

        async def listing(method, path, body=None):
            out = await call(method, path, body)
            if path == '/social/tasks/list':
                return {**out, 'items': [{**item, 'summary_derived': item['body'] == 'from my summary'} for item in out['items']]}
            return out
        turns = SimpleNamespace(closed=lambda: False, withholding=lambda: False, marked={}, generation=0, screen=lambda _, state, *args: state)
        agent = SimpleNamespace(member=AsyncMock(return_value=True), revision=AsyncMock(return_value=0), forget=Mock(), erased={},
                                saved_turns=turns, summaries_rechecked=True)
        cog = SimpleNamespace(user=SimpleNamespace(id=99), profiles=False, capabilities=(), guild_id=123, workshop_id=456, agent=agent, api=listing,
                              get_channel=lambda _: None)
        click = SimpleNamespace(user=SimpleNamespace(id=10), channel_id=999, guild_id=None, message=SimpleNamespace(author=cog.user),
                                response=SimpleNamespace(is_done=lambda: False))
        with __import__('unittest.mock').mock.patch('fri.fri_panel.reply', new=AsyncMock()) as reply:
            seen = []
            for rechecked, withholding in ((True, False), (False, False), (True, True)):
                agent.summaries_rechecked, turns.withholding = rechecked, lambda held=withholding: held
                await panel.show(cog, click, {**DM})
                seen.append(reply.await_args.kwargs['embed'].description)
            assert 'from my summary' in seen[0] and all('plain one' in text for text in seen)
            assert 'from my summary' not in seen[1] and 'from my summary' not in seen[2]
    asyncio.run(scenario())
