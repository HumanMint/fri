"""NX1: a direct reply to Fri's own answer outside its channels reads that answer, while all it drew on stands."""

import asyncio
import copy
import datetime as dt
import json
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import discord
import pytest

from compat_tests.mention_helpers import environment
from fri.fri_agent import Agent
from fri.fri_chat import ChatResult
from fri.fri_mentions import CONTEXT_CHANGED

OLD = 'the cat one is mine btw'
ANSWER = 'kev’s, the cat one. the other one is mid'
AGAIN = 'cause the cat has range. keep up'


def deleted():
    return discord.NotFound(SimpleNamespace(status=404, reason='Not Found'), 'deleted')


def world(monkeypatch, tmp_path, *, channel_id=8):
    fri, agent, store, controller, channel, message, calls, rows = environment(monkeypatch, tmp_path, channel_id=channel_id)
    async def fetch(mid):
        if mid not in rows:
            raise deleted()
        return rows[mid]
    channel.fetch_message.side_effect = fetch
    clock = [0.0]  # Seconds added to the invitation module's monotonic clock: a receipt's lifetime.
    monkeypatch.setattr('fri.fri_mentions.time', SimpleNamespace(time=time.time, monotonic=lambda: time.monotonic()+clock[0]))

    def fri_post(text, age=0):
        post = message(text, user=99, age=age)
        post.author.bot = True
        return post
    return SimpleNamespace(fri=fri, agent=agent, store=store, controller=controller, channel=channel, message=message,
                           calls=calls, rows=rows, fri_post=fri_post, clock=clock)


def reply_to(event, target):
    event.reference = SimpleNamespace(message_id=target.id, channel_id=target.channel.id)
    return event


async def handled(w, event, reply, *, age=0):
    """Fri answers `event` with `reply`: the context the model got, and Fri's delivered post."""
    w.fri.chat_once.reset_mock()
    w.fri.chat_once.return_value = ChatResult(status='completed', reply=reply)
    event.reply.return_value = sent = w.fri_post(reply, age)
    with patch('fri.fri_agent.asyncio.sleep', new=AsyncMock()):
        await w.agent.handle(event)
    context = w.fri.chat_once.await_args.args[1] if w.fri.chat_once.await_args else None
    return context, sent


async def opened(w):
    """Someone's post outside Fri's channels (old enough not to be nearby), a ping replying to it, Fri's answer."""
    old = w.message(OLD, user=30, age=7*3600)
    ping = reply_to(w.message('<@99> which one is better', user=20, age=120), old)
    context, answer = await handled(w, ping, ANSWER, age=110)
    assert context['invited_context'][0]['text'] == OLD  # The first answer drew on it.
    ping.reply.assert_awaited_once()
    return old, ping, answer


def own(context):
    return [row for row in context.get('invited_context', []) if row.get('fri')]


def tracked(w, event):
    """The authors the follow-up's mention grant fences on: Gene's scoped privacy record for it."""
    with w.store.connection() as db:
        row = db.execute('SELECT profiles FROM mention_grants WHERE source_id=?', (str(event.id),)).fetchone()
    return set(json.loads(row[0])) if row else set()


def follow_up(w, target, *, user=40, age=30):
    return reply_to(w.message('<@99> why that one tho', user=user, age=age), target)


# Fail on main: the answer is never read.

def test_a_reply_to_fris_outside_answer_reads_that_answer(monkeypatch, tmp_path):
    async def scenario():
        w = world(monkeypatch, tmp_path)
        try:
            _, ping, answer = await opened(w)
            event = follow_up(w, answer)
            context, _ = await handled(w, event, AGAIN)
            rows = own(context)
            assert [row['text'] for row in rows] == [ANSWER]
            assert rows[0]['referenced'] and rows[0]['source']['id'] == str(answer.id)
            assert rows[0]['source']['user_id'] == '99' and 'privacy_revision' not in rows[0]
            # Fri's own words, never the post they drew on: that stays where the first invitation read it.
            assert OLD not in json.dumps(context['invited_context'])
            assert [row['source']['id'] for row in context['invited_context'] if not row.get('fri')] == [str(ping.id)]
            # Every author the answer drew on is fenced by this ping's grant at Gene, like a nearby author.
            assert {'20', '30', '40'} <= tracked(w, event)
            assert event.reply.await_args.args[0] == AGAIN
        finally:
            await w.fri.close()
    asyncio.run(scenario())


@pytest.mark.parametrize('when', ['refetch', 'model'])
def test_an_opt_out_by_an_author_the_answer_drew_on_stops_the_follow_up(monkeypatch, tmp_path, when):
    """Checked again before the model and before delivery, as a nearby author's would be."""
    async def scenario():
        w = world(monkeypatch, tmp_path)
        try:
            old, _, answer = await opened(w)
            event = follow_up(w, answer)
            fetch, fetches = w.channel.fetch_message.side_effect, []
            async def watched(mid):
                if mid == old.id:
                    fetches.append(mid)
                    if when == 'refetch' and len(fetches) == 2:  # Collect's read, then its last check's.
                        w.store.personal_control('30', 'disable')
                return await fetch(mid)
            w.channel.fetch_message.side_effect = watched
            async def respond(_, context):
                assert [row['text'] for row in own(context)] == [ANSWER]
                if when == 'model':
                    w.store.personal_control('30', 'disable')
                return ChatResult(status='completed', reply='the cat, obviously')
            w.fri.chat_once.reset_mock()
            w.fri.chat_once.side_effect = respond
            event.reply.return_value = w.fri_post('the cat, obviously')
            with patch('fri.fri_agent.asyncio.sleep', new=AsyncMock()):
                await w.agent.handle(event)
            assert [item.args[0] for item in event.reply.await_args_list] == [CONTEXT_CHANGED]
            assert w.fri.chat_once.await_count == (1 if when == 'model' else 0)
        finally:
            await w.fri.close()
    asyncio.run(scenario())


# Guards: each passes on main, and must still behave as today.

@pytest.mark.parametrize('elapsed', [15*60+1, 3600])
def test_an_answer_older_than_fifteen_minutes_is_read_as_before(monkeypatch, tmp_path, elapsed):
    async def scenario():
        w = world(monkeypatch, tmp_path)
        try:
            _, _, answer = await opened(w)
            w.clock[0] = elapsed
            context, _ = await handled(w, follow_up(w, answer), AGAIN)
            assert not own(context) and ANSWER not in json.dumps(context['invited_context'])
        finally:
            await w.fri.close()
    asyncio.run(scenario())


@pytest.mark.parametrize('raw', [True, False])  # Whether Discord's delete or edit event reached Fri.
@pytest.mark.parametrize('change', ['delete', 'edit'])
@pytest.mark.parametrize('target', ['answer', 'ping', 'old'])
def test_an_answer_whose_posts_changed_is_read_as_before(monkeypatch, tmp_path, target, change, raw):
    """Fri's answer deleted or edited, or a post it drew on deleted or edited, by anyone."""
    async def scenario():
        w = world(monkeypatch, tmp_path)
        try:
            old, ping, answer = await opened(w)
            post = {'answer': answer, 'ping': ping, 'old': old}[target]
            if change == 'delete':
                del w.rows[post.id]
                if raw:
                    w.agent.unsend(w.channel.id, [post.id])
            else:
                edited = copy.copy(post)
                edited.content, edited.edited_at = post.content+' (nvm)', dt.datetime.now(dt.timezone.utc)
                w.rows[post.id] = edited
                if raw:
                    w.agent.edit(w.channel.id, edited)
            context, _ = await handled(w, follow_up(w, answer), AGAIN)
            assert not own(context) and ANSWER not in json.dumps(context['invited_context'])
        finally:
            await w.fri.close()
    asyncio.run(scenario())


@pytest.mark.parametrize('author', ['20', '30'])
@pytest.mark.parametrize('control', ['disable', 'erase'])
def test_an_answer_drawing_on_someone_who_opted_out_is_read_as_before(monkeypatch, tmp_path, author, control):
    async def scenario():
        w = world(monkeypatch, tmp_path)
        try:
            _, _, answer = await opened(w)
            w.store.erase_user(author) if control == 'erase' else w.store.personal_control(author, 'disable')
            context, _ = await handled(w, follow_up(w, answer), AGAIN)
            assert not own(context) and ANSWER not in json.dumps(context['invited_context'])
        finally:
            await w.fri.close()
    asyncio.run(scenario())


def test_a_restart_forgets_every_answer(monkeypatch, tmp_path):
    async def scenario():
        w = world(monkeypatch, tmp_path)
        try:
            _, _, answer = await opened(w)
            restarted = w.fri.agent = Agent(w.fri)
            restarted.state, restarted.record = w.agent.state, AsyncMock()
            w.agent = restarted
            context, _ = await handled(w, follow_up(w, answer), AGAIN)
            assert not own(context)
        finally:
            await w.fri.close()
    asyncio.run(scenario())


# Review round 1: a withdrawal or expiry during a check's last wait still stops the answer reaching the model or a reply.

def taking_back(w, target, post, active):
    """Its API, with `post` taken back (`target`: how) during the second privacy read of a check while `active`."""
    api, reads, done = w.fri.api, [0], [False]

    async def watched(method, path, payload=None):
        result = await api(method, path, payload)
        if active[0] and path == '/chat/mentions/profiles':
            reads[0] += 1
            if reads[0] == 2:  # The check's last wait, after every refetch.
                if target == 'delete':
                    w.rows.pop(post.id)
                    w.agent.unsend(w.channel.id, [post.id])
                else:
                    changed = copy.copy(post)
                    changed.content = 'TAKEN BACK'
                    changed.edited_at = dt.datetime.now(dt.timezone.utc)
                    w.rows[post.id] = changed
                    w.agent.edit(w.channel.id, changed)
                done[0] = True
        return result
    return watched, done


# With fri #150 (link cards): a card's picture an answer may have described is part of what its receipt names.

PICTURE = 'https://images-ext-1.discordapp.net/external/abc/https/site.test/card.png'


def carded(w, *, age=7*3600):
    """A member's post whose link card has a picture Fri can look at (see fri_images.stills)."""
    post = w.message('https://site.test/page', user=30, age=age)
    post.embeds = [discord.Embed.from_dict({'type': 'article', 'url': 'https://site.test/page', 'title': 'A page',
        'image': {'url': 'https://site.test/card.png', 'proxy_url': PICTURE, 'width': 100, 'height': 100}})]
    return post

