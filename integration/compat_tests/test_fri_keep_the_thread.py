"""Fri keeps its own words after reading the channel it's talking in (K4), and a read leaves out posts from before their
author's last memory removal (B1). Against the real controller, with a scripted model.
"""
import asyncio
import time
from types import SimpleNamespace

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


# B1: a read leaves out what its author said before their last memory removal.

LATER = 'the synthetic plan moved to beta'
B1_WINDOWS = ['recent', 'since_my_last_message', 'pins']


async def removed(monkeypatch, tmp_path, how):
    """As answered, but member 30 turns memory off and on again as the model is first asked, with a cutoff between
    PLAN (a minute ago) and LATER (half a minute ago, before the question)."""
    def removal(w):
        if not hasattr(w, 'later'):
            w.store.personal_control('30', 'disable', discord_at=time.time()-45)
            w.store.personal_control('30', 'enable')
            w.later = post(w.message, LATER, age=30, pinned=True)
    return await answered(monkeypatch, tmp_path, how, during=removal)


def snowflake_at(item):
    return discord.utils.snowflake_time(item.id).timestamp()


@pytest.mark.parametrize('how', B1_WINDOWS)
def test_a_post_from_before_its_authors_last_memory_removal_is_not_shown(monkeypatch, tmp_path, how):
    async def scenario():
        w = await removed(monkeypatch, tmp_path, how)
        try:
            profile = await w.agent.profile(1, 30)  # The real controller's cutoff, between the two posts.
            assert profile['removed_at'] > 0 and snowflake_at(w.said) <= profile['removed_at_discord'] < snowflake_at(w.later)
            assert PLAN not in str(w.sent)  # Never shown to the model.
            assert PLAN not in str(w.turn) and str(w.said.id) not in (w.turn['drew_on'] or ())
            assert PLAN not in str(await w.agent.context_messages(1))  # Nor in the echo.
            assert PLAN not in str(w.store.chat_context('123', 'public:1', '20'))
        finally:
            await w.fri.close()
    asyncio.run(scenario())


@pytest.mark.parametrize('how', B1_WINDOWS)
def test_a_post_after_the_removal_is_shown_and_the_reply_kept(monkeypatch, tmp_path, how):
    async def scenario():
        w = await removed(monkeypatch, tmp_path, how)
        try:
            assert LATER in str(w.sent) and w.texts == [ANSWER]
            assert w.turn['reply'] == ANSWER and w.turn['verbatim'] is True
            assert [r['user_id'] for r in w.turn['provenance']] == ['30'] and str(w.later.id) in w.turn['drew_on']
            assert await kept(w) == ([ANSWER], [ANSWER])
        finally:
            await w.fri.close()
    asyncio.run(scenario())


@pytest.mark.parametrize('how', B1_WINDOWS)
def test_a_member_who_never_removed_anything_is_unaffected(monkeypatch, tmp_path, how):
    async def scenario():
        w = await answered(monkeypatch, tmp_path, how)
        try:
            profile = await w.agent.profile(1, 30)
            assert profile['removed_at'] == 0 and profile['removed_at_discord'] == 0  # 0: never removed anything.
            assert PLAN in str(w.sent) and w.turn['reply'] == ANSWER and w.turn['verbatim'] is True
            assert await kept(w) == ([ANSWER], [ANSWER])
        finally:
            await w.fri.close()
    asyncio.run(scenario())


# D1: a source deleted while the reply is saved leaves no echo, read or live view alike.

def deleting_during_the_save(w):
    """Wraps Fri's controller calls once: after the real /chat/turn answers, before Fri has its result, the post the
    reply drew on is deleted."""
    if hasattr(w, 'saving'):
        return
    api = w.saving = w.fri.api

    async def saving(method, path, payload=None):
        result = await api(method, path, payload)
        if path == '/chat/turn' and w.said.id in w.rows:
            w.rows.pop(w.said.id)
            await delete(w, w.said.id)
        return result
    w.fri.api = saving


@pytest.mark.parametrize('how', ['recent', 'since_my_last_message', 'pins', 'ping', 'live'])
def test_a_source_deleted_while_the_reply_saves_leaves_no_echo(monkeypatch, tmp_path, how):
    async def scenario():
        w = await answered(monkeypatch, tmp_path, how, during=deleting_during_the_save)
        try:
            assert w.texts == [ANSWER] and w.said.id not in w.rows
            assert ANSWER not in str(await w.agent.context_messages(1))  # Not in the live view.
            asked = len(w.sent)
            later = post(w.message, 'fri and then?', user=40, age=0)
            delivered(later)
            await w.agent.handle(later)
            await settled(w)
            assert len(w.sent) > asked and ANSWER not in str(w.sent[asked])  # Nor in the next request.
        finally:
            await w.fri.close()
    asyncio.run(scenario())
