"""The access checks ask Discord about separate things at the same time. Nothing else about them changes: each still
runs where it did, asks no more than before, refuses for the reason that came first one by one, and leaves nothing
running once it ends."""
import asyncio
import copy
from types import MethodType, SimpleNamespace

import discord
import pytest

from compat_tests.fri_actions_helpers import harness
from compat_tests.fri_read_fences_helpers import model
from compat_tests.mention_helpers import environment
from compat_tests.test_fri_member_profiles import GAMING, GENERAL, world
from fri.fri import Fri
from fri.fri_actions import Actions
from fri.fri_errors import GateClosed
from fri.fri_mentions import Invitation
from fri.fri_scope import ahead

DENIED = discord.Permissions.none()


def failure(kind=discord.Forbidden, status=403):
    return kind(SimpleNamespace(status=status, reason='synthetic'), 'synthetic')


def together(guild, count):
    """Each read of this guild answers only once `count` of them wait at once: one by one, they never would."""
    waiting, asked = [], []

    def held(name):
        real = getattr(guild, name)

        async def fetch(*args):
            asked.append((name, *args))
            waiting.append(gate := asyncio.Event())
            if len(waiting) == count:
                for event in waiting:
                    event.set()
                waiting.clear()
            await asyncio.wait_for(gate.wait(), 2)
            return await real(*args)
        setattr(guild, name, fetch)
    for name in ('fetch_channel', 'fetch_roles', 'fetch_member'):
        if hasattr(guild, name):
            held(name)
    return asked


def leftover():
    return [task for task in asyncio.all_tasks() if task is not asyncio.current_task()]


def test_the_first_error_in_order_wins_and_nothing_outlives_the_block():
    async def fail(delay, error):
        await asyncio.sleep(delay)
        raise error

    async def scenario():
        with pytest.raises(KeyError):  # Though the second failed long before it.
            async with ahead(fail(0.02, KeyError()), fail(0, ValueError()), asyncio.sleep(60)) as (first, second, _):
                await first
                await second
        assert not leftover()

        async def turn():
            async with ahead(asyncio.sleep(60), asyncio.sleep(60)) as (first, _):
                await first
        running = asyncio.create_task(turn())
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        assert len(leftover()) == 3
        running.cancel()
        with pytest.raises(asyncio.CancelledError):
            await running
        assert not leftover()
    asyncio.run(scenario())


@pytest.fixture
def ping(monkeypatch, tmp_path):
    fri, agent, _, _, channel, message, _, _ = environment(monkeypatch, tmp_path)
    return SimpleNamespace(fri=fri, agent=agent, channel=channel, guild=channel.guild,
                           invitation=Invitation(agent, message('<@99> hi', user=20)))


def test_a_pings_access_asks_two_things_at_once_twice(ping):
    async def scenario():
        asked = together(ping.guild, 2)
        assert await ping.invitation.access()
        assert sorted(asked[:2]) == [('fetch_channel', 8), ('fetch_roles',)]
        assert sorted(asked[2:]) == [('fetch_member', 20), ('fetch_member', 99)]
        assert not leftover()
        await ping.fri.close()
    asyncio.run(scenario())


@pytest.mark.parametrize('slow', ['fetch_channel', 'fetch_roles'])
def test_a_member_who_leaves_while_the_channel_is_looked_up_gets_no_answer(ping, slow):
    async def scenario():
        guild, left, real, member = ping.guild, [], getattr(ping.guild, slow), ping.guild.fetch_member

        async def wait(*args):
            await asyncio.sleep(0.02)  # Anything asked beside it has its answer by now.
            left.append(20)
            return await real(*args)

        async def fetch_member(user):
            if user in left:
                raise failure(discord.NotFound, 404)
            return await member(user)
        setattr(guild, slow, wait)
        guild.fetch_member = fetch_member
        assert not await ping.invitation.current(check_evidence=False)
        assert ping.invitation.refusal == 'check failed: NotFound' and not leftover()
        await ping.fri.close()
    asyncio.run(scenario())


@pytest.mark.parametrize('broken, reason', [
    ({'nsfw': True, 'roles': True, 'members': True}, 'nsfw channel'),
    ({'roles': True, 'members': True}, 'check failed: Forbidden'),
    ({'channel': True, 'roles': True, 'members': True}, 'check failed: NotFound'),
    ({'bot': True}, 'member changed'),
])
def test_a_ping_is_refused_for_what_came_first(ping, broken, reason):
    async def scenario():
        guild, channel = ping.guild, copy.copy(ping.channel)
        channel.nsfw = 'nsfw' in broken

        async def fetch_channel(_):
            await asyncio.sleep(0.02)  # Last to answer, first to count.
            if 'channel' in broken:
                raise failure(discord.NotFound, 404)
            return channel

        async def fetch_roles():
            if 'roles' in broken:
                raise failure()
            return []

        async def fetch_member(user):
            if 'members' in broken:
                raise failure(discord.DiscordServerError, 500)
            return SimpleNamespace(id=user, bot=True)
        guild.fetch_channel, guild.fetch_roles, guild.fetch_member = fetch_channel, fetch_roles, fetch_member
        assert not await ping.invitation.current(check_evidence=False)
        assert ping.invitation.refusal == reason and not leftover()
        await ping.fri.close()
    asyncio.run(scenario())


def ask(w, text='fri hi'):
    return w.fri.talk(123, GENERAL, 20, text, 'public', event=w.message(GENERAL, text))


def test_the_authors_gate_asks_for_the_channel_and_roles_at_once_after_the_member(monkeypatch, tmp_path):
    async def scenario():
        w = world(monkeypatch, tmp_path)
        w.fri.chat_once = MethodType(Fri.chat_once, w.fri)
        gates = []

        async def respond(text, context, ready=None):
            guild, order = w.channels[GENERAL].guild, []
            member = guild.fetch_member
            asked = together(guild, 2)

            async def fetch_member(user):
                order.append(list(asked))
                return await member(user)
            guild.fetch_member = fetch_member
            await asyncio.wait_for(ready(), 5)
            gates.append((order, sorted(asked)))
            raise asyncio.CancelledError  # The gate is what's under test.
        w.fri.chat = SimpleNamespace(respond=respond)
        try:
            with pytest.raises(asyncio.CancelledError):
                await ask(w)
            assert gates == [([[]], [('fetch_channel', GENERAL), ('fetch_roles',)])]
        finally:
            await w.fri.close()
    asyncio.run(scenario())


def test_a_channel_closed_while_the_gate_looks_up_the_member_never_reaches_the_model(monkeypatch, tmp_path):
    async def scenario():
        w = world(monkeypatch, tmp_path)
        w.fri.chat_once = MethodType(Fri.chat_once, w.fri)
        guild, sent = w.channels[GENERAL].guild, []
        real = model(sent, GENERAL, 'hi')
        member = guild.fetch_member

        async def slow(user):
            await asyncio.sleep(0.02)  # Anything asked beside it has its answer by now.
            lose(w, GENERAL)
            return await member(user)

        async def respond(text, context, ready=None):
            guild.fetch_member = slow
            return await real.respond(text, context, ready=ready)
        w.fri.chat = SimpleNamespace(respond=respond)
        try:
            with pytest.raises(GateClosed):
                await ask(w)
            assert not sent
        finally:
            await w.fri.close()
    asyncio.run(scenario())


def test_a_turn_cancelled_at_its_gate_leaves_no_request_running(monkeypatch, tmp_path):
    async def scenario():
        w = world(monkeypatch, tmp_path)
        w.fri.chat_once = MethodType(Fri.chat_once, w.fri)
        guild, running = w.channels[GENERAL].guild, []

        async def never(*_):
            running.append(1)
            try:
                await asyncio.Event().wait()
            finally:
                running.pop()

        async def respond(text, context, ready=None):
            guild.fetch_channel = guild.fetch_roles = never
            await ready()
        w.fri.chat = SimpleNamespace(respond=respond)
        turn = asyncio.create_task(ask(w))
        try:
            async with asyncio.timeout(5):
                while len(running) < 2:
                    await asyncio.sleep(0.01)
            turn.cancel()
            with pytest.raises(asyncio.CancelledError):
                await turn
            assert not running and not leftover()
        finally:
            await w.fri.close()
    asyncio.run(scenario())


def test_the_recheck_reads_every_channel_at_once(monkeypatch, tmp_path):
    async def scenario():
        fri, agent, channels, _ = harness(monkeypatch, tmp_path)
        actions = Actions(agent, 20, 999, False)
        actions.sources = {'1', '2'}
        guild = channels[1].guild
        try:
            asked = together(guild, 3)
            assert {'1', '2'} <= set(await actions.channels(fresh=True))
            assert sorted(asked) == [('fetch_channel', 1), ('fetch_channel', 2), ('fetch_roles',)]

            async def fetch(cid):
                if cid == 2:
                    raise failure()
                return channels[cid]
            guild.fetch_channel = fetch
            guild.fetch_roles = lambda: asyncio.sleep(0, [])
            left = await actions.channels(fresh=True)
            assert not {'1', '2'} & set(left) and left  # One unreadable answer drops all it read, as before.
            assert not leftover()
        finally:
            await fri.close()
    asyncio.run(scenario())


def test_a_channel_closed_during_the_last_checks_first_read_is_seen_by_the_wider_one(monkeypatch, tmp_path):
    async def scenario():
        w = world(monkeypatch, tmp_path)
        actions, asked = Actions(w.fri.agent, 20, GENERAL, True), []
        actions.sources, real = {str(GENERAL), str(GAMING)}, actions.channels

        async def look(fresh=False, around=False, memes=True):
            asked.append(around)
            result = await real(fresh=fresh, around=around, memes=memes)
            if not around:
                await asyncio.sleep(0.02)  # A slow answer: a read beside it would be over by now.
                lose(w, GAMING)
            return result
        try:
            assert await actions.valid()  # While both are open.
            actions.channels = look
            assert not await actions.valid() and asked == [False, True]
        finally:
            await w.fri.close()
    asyncio.run(scenario())


def reading(monkeypatch, tmp_path):
    """Asked in #general, Fri reads #gaming, then answers. Returns the world and the requests the model got."""
    w = world(monkeypatch, tmp_path)
    posts = [w.message(GAMING, f'raid {n}', user=30+n, age=100-n) for n in range(4)]
    for post in posts:
        post.created_at, post.jump_url = discord.utils.snowflake_time(post.id), f'https://discord.com/channels/123/{GAMING}/{post.id}'

    async def history(**_):
        for post in reversed(posts):
            yield post
    w.channels[GAMING].history = history
    w.fri.chat_once = MethodType(Fri.chat_once, w.fri)
    w.fri.chat = model(sent := [], GAMING, 'they plan a raid')
    return w, sent


def lose(w, cid):
    """The member can't read this channel any more, as Discord has it; the cache hasn't heard."""
    closed = copy.copy(w.channels[cid])
    closed.permissions_for = lambda who: DENIED if getattr(who, 'id', 0) == 20 else discord.Permissions.all()
    guild = w.channels[cid].guild
    guild.fetch_channel.side_effect = lambda asked: closed if asked == cid else w.channels[asked]


@pytest.mark.parametrize('lost', [None, GENERAL, GAMING])
def test_access_lost_while_fri_answers_keeps_the_answer_back(monkeypatch, tmp_path, lost):
    # The turn's own channel too, though the other one it read stays readable.
    async def scenario():
        w, sent = reading(monkeypatch, tmp_path)
        respond = w.fri.chat.respond

        async def answer_then_lose(*args, **kwargs):
            result = await respond(*args, **kwargs)
            if len(sent) == 2 and lost:
                lose(w, lost)
                if lost == GENERAL:  # Heard of, for the channel the turn itself names.
                    w.channels[GENERAL].permissions_for = lambda who: DENIED if getattr(who, 'id', 0) == 20 else discord.Permissions.all()
            return result
        w.fri.chat.respond = answer_then_lose
        try:
            result = await ask(w, 'fri whats up in gaming')
            assert len(sent) == 2 and ('they plan a raid' in result.reply) is (lost is None)
            assert lost is None or 'access or memory changed' in result.reply.lower()
            if lost is None:  # Four authors, one question: the read's, and the last check's.
                asked = [len(payload['user_ids']) for path, payload in w.calls if path == '/agent/contexts']
                assert asked[-2:] == [4, 4]
        finally:
            await w.fri.close()
    asyncio.run(scenario())


def test_access_lost_before_the_second_request_still_reports_what_the_tool_did(monkeypatch, tmp_path):
    async def scenario():
        w, sent = reading(monkeypatch, tmp_path)
        respond = w.fri.chat.respond

        async def save(self, action):
            self.sources.add(str(GAMING))
            lose(w, GAMING)  # While Fri signs in again.
            return {'kind': action['kind'], 'version': 3, 'id': 'w1', 'title': 'raid plan', 'accepted': True}
        monkeypatch.setattr(Actions, 'execute', save)

        async def respond_saving(text, context, ready=None):
            result = await respond(text, context, ready=ready)
            if len(sent) == 1:
                result.action = {'kind': 'work_save'}
            return result
        w.fri.chat.respond = respond_saving
        try:
            result = await ask(w, 'fri save the raid plan')
            assert len(sent) == 1 and 'your work was saved' in result.reply.lower()
        finally:
            await w.fri.close()
    asyncio.run(scenario())
