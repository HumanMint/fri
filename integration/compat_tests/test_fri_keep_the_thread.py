"""Fri keeps its own words after reading the channel it's talking in (K4), and an empty live view takes in the
channel's recent posts once, without a read (K5). Against the real controller, with a scripted model.
"""
import asyncio
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import discord
import pytest

from compat_tests.mention_helpers import environment
from compat_tests.test_fri_member_profiles import DM, GAMING, GENERAL
from compat_tests.test_fri_member_profiles import model as model_call
from compat_tests.test_fri_member_profiles import world as profiles_world
from compat_tests.test_fri_saved_withdrawal import delete, edit, edited
from compat_tests.test_fri_times import delivered, model
from compat_tests.test_fri_unsend import no_debounce
from fri.fri_chat import ChatResult
from fri.fri_errors import ControllerUnavailable
from fri.fri_mentions import MAX_MESSAGES, NEARBY_SECONDS

PLAN = 'the synthetic plan is alpha'
ANSWER = 'the plan was alpha, obviously'
WINDOWS = ['ping', 'recent', 'since_my_last_message', 'pins']


def history_of(rows, calls=None, failing=None):
    """Discord's history over `rows`, with or without `before`, as discord.py takes it."""
    async def history(*, limit=100, after=None, before=None, oldest_first=None):
        if calls is not None:
            calls.append({'limit': limit, 'after': after, 'before': before})
        if failing:
            raise discord.HTTPException(SimpleNamespace(status=500, reason='synthetic'), 'synthetic')
        found = sorted((m for m in rows.values() if (before is None or m.id < before.id) and
                        (after is None or discord.utils.snowflake_time(m.id) > after)),
                       key=lambda m: m.id, reverse=not oldest_first)
        for item in found[:limit]:
            yield item
    return history


def post(message, text, *, user=30, age=60, bot=False, pinned=False):
    item = message(text, user=user, age=age)
    item.author.bot = bot
    item.created_at = discord.utils.snowflake_time(item.id)
    item.jump_url = f'https://discord.com/channels/123/1/{item.id}'
    item.pinned = pinned
    item.reactions = []
    return item


def live_row(item):
    return {'id': str(item.id), 'user_id': str(item.author.id), 'name': item.author.display_name, 'text': item.content,
            'at': time.time(), 'revision': 0, 'gene_error': False}


async def settled(w):
    await asyncio.gather(*w.agent.saved_turns.tasks)


def spied(fri):
    """Every context Fri's own model call gets."""
    contexts, real = [], type(fri).chat_once

    async def chat_once(text, context):
        contexts.append(context)
        return await real(fri, text, context)
    fri.chat_once = chat_once
    return contexts


async def answered(monkeypatch, tmp_path, how, *, during=None):
    """Member 30 said PLAN a minute ago; member 20 asks Fri about it. `how`: 'live', the post in Fri's live view and no
    read, or a read of this channel through one of WINDOWS ('ping' reads it through the ping's own collection).
    `during(w)`: runs as the model answers."""
    tmp_path.mkdir(parents=True, exist_ok=True)
    fri, agent, store, _, channel, message, calls, rows = environment(monkeypatch, tmp_path, channel_id=1)
    no_debounce(monkeypatch)
    fri.data = tmp_path
    fri.capabilities = frozenset((await fri.api('GET', '/fri/contract'))['capabilities'])
    everyone = SimpleNamespace(id=123, name='@everyone')
    channel.guild.default_role, readable = everyone, [True]
    channel.is_nsfw, channel.overwrites = (lambda: False), {}
    channel.permissions_for = lambda who: (discord.Permissions(view_channel=readable[0], read_message_history=True)
                                           if who is everyone else discord.Permissions.all())
    channel.history = history_of(rows)

    async def pins(limit=50):
        for item in [m for m in rows.values() if m.pinned is True][:limit]:
            yield item
    channel.pins = pins
    said = post(message, PLAN, pinned=True)
    agent.filled[1] = time.time()  # K4 alone: the post comes from the live view or the read, never a fill.
    if how == 'live':
        agent.recent[1].append(live_row(said))
    event = post(message, '<@99> what was the plan' if how == 'ping' else 'fri what was the plan', user=20, age=0)
    sent = model(fri, tmp_path, [ANSWER] if how == 'live' else [{'action': {
        'kind': 'read_recent', 'channel_id': '1', 'window': 'recent' if how == 'ping' else how}}, ANSWER])
    contexts = spied(fri)
    w = SimpleNamespace(fri=fri, agent=agent, store=store, channel=channel, message=message, calls=calls, rows=rows,
                        said=said, event=event, sent=sent, texts=delivered(event), readable=readable,
                        contexts=contexts)
    if during:
        handler = fri.chat.transport.handler

        def answering(request):
            during(w)
            return handler(request)
        fri.chat.transport.handler = answering
    await agent.handle(event)
    await settled(w)
    w.turn = next(payload for path, payload in calls if path == '/chat/turn')
    return w


def read_once(w):
    """Whether one of the reply model's requests carried a read's result."""
    return sum(item.get('type') == 'function_call_output' for request in w.sent for item in request['input']) == 1


def fills(w):
    return [read for read in w.reads if read['limit'] == MAX_MESSAGES]


async def kept(w):
    """What's left of Fri's reply: its saved copy, and its row in the live view as the next turn reads it."""
    turns = w.store.chat_context('123', 'public:1', '20')['turns']
    return ([t['reply'] for t in turns if t['reply'] == ANSWER],
            [r['text'] for r in await w.agent.context_messages(1) if r.get('fri')])


def shape(w):
    """The saved turn, with the read post's ID in place of its own (each run posts it under a new one)."""
    turn = {key: w.turn.get(key) for key in ('reply', 'verbatim', 'provenance', 'drew_on', 'audience')}
    return {**turn, 'drew_on': ['said' if i == str(w.said.id) else i for i in turn['drew_on'] or ()]}


async def both(monkeypatch, tmp_path, how, **options):
    live = await answered(monkeypatch, tmp_path/'live', 'live', **options)
    read = await answered(monkeypatch, tmp_path/'read', how, **options)
    return live, read


# K4: saved like a live-view reply.

@pytest.mark.parametrize('how', WINDOWS)
def test_a_read_of_its_own_channel_is_saved_like_a_live_view_reply(monkeypatch, tmp_path, how):
    async def scenario():
        live, read = await both(monkeypatch, tmp_path, how)
        try:
            assert read_once(read) and not read_once(live)  # The read, then the answer; none from the view.
            assert read.texts == [ANSWER] and read.turn['reply'] == ANSWER and read.turn['verbatim'] is True
            assert shape(read) == shape(live)
            assert [r['user_id'] for r in read.turn['provenance']] == ['30'] and shape(read)['drew_on'] == ['said']
            assert await kept(read) == await kept(live) == ([ANSWER], [ANSWER])
        finally:
            await live.fri.close()
            await read.fri.close()
    asyncio.run(scenario())


@pytest.mark.parametrize('how', WINDOWS)
def test_the_next_turn_sees_fris_own_words_saved_and_in_the_live_view(monkeypatch, tmp_path, how):
    async def scenario():
        w = await answered(monkeypatch, tmp_path, how)
        try:
            later = post(w.message, 'fri and then?', user=20, age=0)
            delivered(later)
            await w.agent.handle(later)
            context = w.contexts[-1]
            assert ANSWER in [turn['reply'] for turn in context['turns']]
            assert [(r['name'], r['text']) for r in context['recent'] if r.get('fri')] == [('Fri', ANSWER)]
        finally:
            await w.fri.close()
    asyncio.run(scenario())


# K4: its sources taken back or changed, as for a live-view reply.

async def forget_me(w):
    w.store.erase_user('30')
    w.agent.forget(30, erased=True)  # As Fri carries out the member's own "forget me" (see Fri.talk).


async def memory_off(w):
    w.store.personal_control('30', 'disable')


async def deleted(w):
    w.rows.pop(w.said.id)
    await delete(w, w.said.id)


async def edited_post(w):
    w.rows[w.said.id] = edited(w.said)
    await edit(w, w.rows[w.said.id])


@pytest.mark.parametrize('change, left', [(memory_off, ([], [])), (forget_me, ([], [])), (deleted, ([], [])),
                                          (edited_post, ([ANSWER], [ANSWER]))])
@pytest.mark.parametrize('how', WINDOWS)
def test_its_sources_taken_back_or_edited_leave_it_as_they_leave_a_live_view_reply(monkeypatch, tmp_path, how,
                                                                                   change, left):
    async def scenario():
        live, read = await both(monkeypatch, tmp_path, how)
        try:
            for w in (live, read):
                await change(w)
                await settled(w)
            assert await kept(read) == await kept(live) == left
        finally:
            await live.fri.close()
            await read.fri.close()
    asyncio.run(scenario())


@pytest.mark.parametrize('how', WINDOWS)
def test_a_channel_going_private_narrows_it_as_a_live_view_reply(monkeypatch, tmp_path, how):
    def private(w):
        w.readable[0] = False

    async def scenario():
        open_live, open_read = await both(monkeypatch, tmp_path/'open', how)
        live, read = await both(monkeypatch, tmp_path/'closing', how, during=private)
        try:
            assert shape(read) == shape(live) and read.turn['audience'] == 'conversation'
            assert shape(open_read) == shape(open_live) and open_read.turn['audience'] != 'conversation'
            assert await kept(read) == await kept(live)
        finally:
            for w in (open_live, open_read, live, read):
                await w.fri.close()
    asyncio.run(scenario())


# K4: every other read keeps main's placeholder.

def read_from(w, reads, reply=ANSWER):
    """Fri's model, reading each of `reads` in turn (a channel ID, or 'memory' for its saved chats), then answering."""
    async def respond(text, context):
        done = len(context.get('action_results') or ())
        if done < len(reads):
            return ChatResult(status='completed', action={'kind': 'search_memory', 'query': 'plan'} if reads[done] ==
                              'memory' else {'kind': 'read_recent', 'channel_id': str(reads[done]), 'window': 'recent'})
        return ChatResult(status='completed', reply=reply)
    model_call(w, respond)
    for channel in w.channels.values():
        channel.history = history_of({m.id: m for m in w.posted.values() if m.channel.id == channel.id})


def earlier(kind, channel=None):
    """Main's placeholder for a private read, byte for byte."""
    return (f'Earlier check: {kind}' + (f' in channel {channel}' if channel else '') +
            '. Fetch current evidence for follow-up details; no findings are retained here.')


@pytest.mark.parametrize('where, reads, stored', [
    (GENERAL, [GAMING], earlier('read_recent', GAMING)),  # Another channel.
    (DM, [GENERAL], earlier('read_recent', GENERAL)),  # From a DM.
    (GENERAL, [GENERAL, 'memory'], earlier('search_memory')),  # Mixed: its own channel and another private read.
    (GENERAL, [GENERAL], ANSWER),  # Its own channel alone, for contrast.
])
def test_every_other_read_keeps_the_placeholder(monkeypatch, tmp_path, where, reads, stored):
    async def scenario():
        w = profiles_world(monkeypatch, tmp_path)
        for cid in (GENERAL, GAMING):
            w.message(cid, PLAN, user=30, age=60)
        read_from(w, reads)
        try:
            result, _, _ = await w.say(where, 'fri what was the plan')
            done = w.fri.chat_once.await_args.args[1].get('action_results') or ()
            assert [step['kind'] for step in done] == ['search_memory' if r == 'memory' else 'read_recent' for r in reads]
            turn = [body for path, body in w.calls if path == '/chat/turn'][-1]
            assert turn['reply'] == stored and turn['verbatim'] is (stored == ANSWER)
            assert (result.echo is None) is (stored != ANSWER)
        finally:
            await w.fri.close()
    asyncio.run(scenario())


# K5: an empty live view takes in the channel's recent posts.

async def filling(monkeypatch, tmp_path, *, failing=None):
    fri, agent, store, _, channel, message, calls, rows = environment(monkeypatch, tmp_path, channel_id=1)
    no_debounce(monkeypatch)
    fri.data = tmp_path
    fri.capabilities = frozenset((await fri.api('GET', '/fri/contract'))['capabilities'])
    reads = []
    channel.history = history_of(rows, reads, failing=failing == 'discord')
    w = SimpleNamespace(fri=fri, agent=agent, store=store, channel=channel, message=message, calls=calls, rows=rows,
                        reads=reads, sent=model(fri, tmp_path, ['okay']), contexts=spied(fri))
    if failing == 'controller':
        api = fri.api

        async def once_down(method, path, payload=None):
            if path == '/agent/contexts' and not w.down:
                w.down = True
                raise ControllerUnavailable('synthetic outage')
            return await api(method, path, payload)
        w.down, fri.api = False, once_down
    return w


async def asked(w, text='fri whats going on'):
    event = post(w.message, text, user=20, age=0)
    w.texts = delivered(event)
    await w.agent.handle(event)
    await settled(w)
    return event


def test_an_empty_view_is_filled_with_what_members_may_share(monkeypatch, tmp_path):
    async def scenario():
        w = await filling(monkeypatch, tmp_path)
        try:
            kept_posts = [post(w.message, 'anyone up for a synthetic match', age=300),
                          post(w.message, 'bring snacks', user=35, age=200)]
            post(w.message, 'off the record', user=31, age=250)  # Memory off.
            post(w.message, 'said before turning it off and on', user=32, age=240)
            post(w.message, 'a bot line', user=40, age=230, bot=True)
            post(w.message, 'fri said this', user=99, age=220, bot=True)
            gone, changed = post(w.message, 'deleted during the fill', user=33, age=210), post(
                w.message, 'edited during the fill', user=34, age=205)
            w.store.personal_control('31', 'disable')
            w.store.personal_control('32', 'disable')
            w.store.personal_control('32', 'enable')
            api = w.fri.api

            async def taking_back(method, path, payload=None):  # A delete and an edit land during the profile read.
                if path == '/agent/contexts' and gone.id in w.rows:
                    w.rows.pop(gone.id)
                    await w.fri.on_raw_message_delete(SimpleNamespace(channel_id=1, guild_id=123, message_id=gone.id))
                    w.rows[changed.id] = edited(changed)
                    await w.fri.on_raw_message_edit(SimpleNamespace(channel_id=1, guild_id=123,
                                                                    message=w.rows[changed.id]))
                return await api(method, path, payload)
            w.fri.api = taking_back
            began = time.time()
            event = await asked(w)
            assert not read_once(w) and len(fills(w)) == 1  # No tool call; one history read.
            filled = [r for r in w.contexts[0]['recent'] if 'posted' in r]
            assert [r['id'] for r in filled] == [str(p.id) for p in kept_posts]
            assert [r['id'] for r in w.contexts[0]['recent'] if 'posted' not in r] == [str(event.id)]
            assert all(began <= r['at'] <= time.time() and r['posted'] == discord.utils.snowflake_time(
                int(r['id'])).isoformat(timespec='minutes') for r in filled)
            assert set(filled[0]) == {'id', 'user_id', 'name', 'text', 'at', 'revision', 'gene_error', 'posted'}
            assert w.texts == ['okay']
        finally:
            await w.fri.close()
    asyncio.run(scenario())


def test_a_fill_takes_at_most_the_nearby_window(monkeypatch, tmp_path):
    async def scenario():
        w = await filling(monkeypatch, tmp_path)
        try:
            posts = [post(w.message, f'line {n}', age=100+60*n) for n in range(MAX_MESSAGES+3)]
            post(w.message, 'from this morning', age=NEARBY_SECONDS+600)
            began = time.time()
            await asked(w)
            filled = [r['id'] for r in w.contexts[0]['recent'] if 'posted' in r]
            assert filled == [str(p.id) for p in reversed(posts[:MAX_MESSAGES])]
            assert fills(w)[0]['limit'] == MAX_MESSAGES
            assert abs(fills(w)[0]['after'].timestamp()-(began-NEARBY_SECONDS)) < 5
        finally:
            await w.fri.close()
    asyncio.run(scenario())


def test_a_full_view_keeps_every_row_received_live(monkeypatch, tmp_path):
    async def scenario():
        w = await filling(monkeypatch, tmp_path)
        try:
            for n in range(5):
                post(w.message, f'earlier line {n}', age=300+n)
            event = post(w.message, 'fri hey', user=20, age=0)
            w.agent.recent[1].append(live_row(event))
            live = [{**live_row(event), 'id': str(event.id+1+n), 'text': f'live {n}'} for n in range(29)]
            api = w.fri.api

            async def arriving(method, path, payload=None):  # 29 more come in live during the fill.
                if path == '/agent/contexts' and len(w.agent.recent[1]) == 1:
                    w.agent.recent[1].extend(live)
                return await api(method, path, payload)
            w.fri.api = arriving
            await w.agent.fill(w.channel, event)
            assert [r['id'] for r in w.agent.recent[1]] == [str(event.id), *(r['id'] for r in live)]
        finally:
            await w.fri.close()
    asyncio.run(scenario())


def test_one_fill_per_view(monkeypatch, tmp_path):
    async def scenario():
        w = await filling(monkeypatch, tmp_path)
        try:
            post(w.message, 'an earlier line', age=300)
            first, second = (post(w.message, 'fri hey', user=u, age=0) for u in (20, 21))
            for event in (first, second):
                w.agent.recent[1].append(live_row(event))
            gate, real = asyncio.Event(), w.channel.history

            async def held(**options):
                await gate.wait()
                async for item in real(**options):
                    yield item
            w.channel.history = held
            filling_now = asyncio.create_task(w.agent.fill(w.channel, first, [(None, second, None)]))
            await asyncio.sleep(0)
            await asyncio.wait_for(w.agent.fill(w.channel, second, [(None, first, None)]), 5)  # Meanwhile: no fetch.
            gate.set()
            await filling_now
            assert len(fills(w)) == 1 and sum('posted' in r for r in w.agent.recent[1]) == 1
            w.agent.recent[1].clear()  # The view empty again, within its 15 minutes: still no fetch.
            await w.agent.fill(w.channel, first)
            assert len(fills(w)) == 1
            w.agent.filled[1] -= 900  # Past them, a new view.
            w.agent.recent[1].append(live_row(first))
            await w.agent.fill(w.channel, first)
            assert len(fills(w)) == 2
        finally:
            await w.fri.close()
    asyncio.run(scenario())


def test_no_fill_in_a_dm_for_an_outside_ping_or_an_unaddressed_message(monkeypatch, tmp_path):
    async def scenario():
        w = profiles_world(monkeypatch, tmp_path/'dm')
        w.fri.agent.fill = AsyncMock()
        w.fri.invited_talk = AsyncMock(return_value=ChatResult(status='completed', reply='ok'))
        try:
            await w.fri.talk(123, DM, 20, 'fri hey', 'private', 'member 20', event=w.message(DM, 'fri hey'),
                             addressed=True)
            await w.fri.talk(123, GENERAL, 20, 'hey', 'public', 'member 20', event=w.message(GENERAL, '<@99> hey'),
                             invitation=SimpleNamespace(outside=True), addressed=True)
            await w.fri.talk(123, GENERAL, 20, 'hey', 'public', 'member 20', event=w.message(GENERAL, 'hey'))
            w.fri.agent.fill.assert_not_awaited()
            await w.fri.talk(123, GENERAL, 20, 'fri hey', 'public', 'member 20', event=w.message(GENERAL, 'fri hey'),
                             addressed=True)
            w.fri.agent.fill.assert_awaited_once()  # The same turn, addressed.
        finally:
            await w.fri.close()
        e = await filling(monkeypatch, tmp_path/'unaddressed')
        e.agent.fill = AsyncMock()
        try:
            chatter = post(e.message, 'just chatting here', user=21, age=0)
            await e.agent.handle(chatter)
            await asked(e)
            e.agent.fill.assert_awaited_once()  # Only the addressed one.
        finally:
            await e.fri.close()
    asyncio.run(scenario())


@pytest.mark.parametrize('failing', ['discord', 'controller'])
def test_a_failed_fill_changes_nothing_and_the_reply_still_goes(monkeypatch, tmp_path, failing):
    async def scenario():
        w = await filling(monkeypatch, tmp_path, failing=failing)
        try:
            post(w.message, 'an earlier line', age=300)
            event = await asked(w)
            assert w.texts == ['okay'] and len(fills(w)) == 1
            assert [r['id'] for r in w.contexts[0]['recent']] == [str(event.id)]
        finally:
            await w.fri.close()
    asyncio.run(scenario())


def test_filled_posts_are_context_never_news(monkeypatch, tmp_path):
    async def scenario():
        w = await filling(monkeypatch, tmp_path)
        heard = Mock()
        w.agent.ensure_memes().heard = heard
        try:
            posts = [post(w.message, 'help, is the server broken?', age=300), post(w.message, 'lmao', user=31, age=200)]
            await asked(w)
            assert sum('posted' in r for r in w.agent.recent[1]) == 2
            assert not {call.args[0].id for call in heard.call_args_list} & {p.id for p in posts}
            requests = len(w.sent)
            w.agent.last_spoke.clear()
            await w.agent.attend()
            assert len(w.sent) == requests  # No attention call over them.
            assert all(not p.reply.await_count for p in posts) and all(not p.add_reaction.await_count for p in posts)
        finally:
            await w.fri.close()
    asyncio.run(scenario())
