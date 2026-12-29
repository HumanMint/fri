"""What the access checks may ask at the same time, and what they may not: an answer that is judged is never asked for
earlier, relative to the others, than one by one. Otherwise it ages while a slower one is awaited, and access lost
meanwhile is missed."""
import asyncio
import contextlib
import copy
from types import MethodType, SimpleNamespace

import discord
import pytest

from compat_tests.fri_read_fences_helpers import model
from compat_tests.mention_helpers import environment
from compat_tests.test_fri_member_profiles import GAMING, GENERAL, world
from fri.fri import Fri
from fri.fri_actions import Actions
from fri.fri_errors import GateClosed
from fri.fri_mentions import Invitation

DENIED = discord.Permissions.none()


def failure(kind=discord.Forbidden, status=403):
    return kind(SimpleNamespace(status=status, reason='synthetic'), 'synthetic')


def slowed(guild, name, then, *only):
    """This read of the guild (for these arguments) takes a while, and `then` happens before its answer."""
    real = getattr(guild, name)

    async def fetch(*args):
        if not only or args == only:
            await asyncio.sleep(0.02)  # Anything asked beside it has its answer by now.
            answer = await real(*args)
            then()
            return answer
        return await real(*args)
    fetch.real = real
    setattr(guild, name, fetch)


def by_roles(channel):
    """The channel as only members of a server with no role 7 can read it: what the fetched roles say decides."""
    kind = type('ByRoles', (type(channel),), {'permissions_for': lambda self, who: (
        DENIED if 7 in getattr(self.guild, '_roles', {}) else discord.Permissions.all())})
    return kind(**{key: value for key, value in vars(channel).items() if key != 'permissions_for'})


def lose_role(guild):
    async def fetch_roles():
        return [SimpleNamespace(id=7)]
    guild.fetch_roles = fetch_roles


def leftover():
    return [task for task in asyncio.all_tasks() if task is not asyncio.current_task()]


@pytest.fixture
def ping(monkeypatch, tmp_path):
    fri, agent, _, _, channel, message, _, _ = environment(monkeypatch, tmp_path)
    return SimpleNamespace(fri=fri, agent=agent, channel=channel, guild=channel.guild,
                           invitation=Invitation(agent, message('<@99> hi', user=20)))


def test_a_pings_access_asks_for_both_members_at_once_and_only_after_the_rest(ping):
    async def scenario():
        guild, asked, both = ping.guild, [], asyncio.Event()

        def noted(name):
            real = getattr(guild, name)

            async def fetch(*args):
                asked.append((name, *args))
                if name == 'fetch_member':
                    if len(asked) == 4:
                        both.set()
                    await asyncio.wait_for(both.wait(), 2)  # One by one, the second would never be asked.
                return await real(*args)
            setattr(guild, name, fetch)
        for name in ('fetch_channel', 'fetch_roles', 'fetch_member'):
            noted(name)
        assert await ping.invitation.access()
        assert asked == [('fetch_channel', 8), ('fetch_roles',), ('fetch_member', 20), ('fetch_member', 99)]
        await ping.fri.close()
    asyncio.run(scenario())


def test_a_ping_cancelled_at_the_members_leaves_no_request_running(ping):
    async def scenario():
        running = []

        async def never(user):
            running.append(user)
            try:
                await asyncio.Event().wait()
            finally:
                running.remove(user)
        ping.guild.fetch_member = never
        check = asyncio.create_task(ping.invitation.current(check_evidence=False))
        async with asyncio.timeout(5):
            while len(running) < 2:
                await asyncio.sleep(0.01)
        check.cancel()
        with pytest.raises(asyncio.CancelledError):
            await check
        assert not running and not leftover()
        await ping.fri.close()
    asyncio.run(scenario())


def test_a_role_lost_while_a_pings_channel_is_looked_up_gets_no_answer(ping):
    async def scenario():
        guild, channel = ping.guild, by_roles(ping.channel)

        async def fetch_channel(_):
            return channel
        guild.fetch_channel = fetch_channel
        assert await ping.invitation.current(check_evidence=False)
        slowed(guild, 'fetch_channel', lambda: lose_role(guild))
        assert not await ping.invitation.current(check_evidence=False)
        assert ping.invitation.refusal == 'missing permissions'
        await ping.fri.close()
    asyncio.run(scenario())


@pytest.mark.parametrize('slow', ['fetch_channel', 'fetch_roles'])
def test_a_member_who_leaves_while_the_channel_is_looked_up_gets_no_answer(ping, slow):
    async def scenario():
        guild, left, member = ping.guild, [], ping.guild.fetch_member

        async def fetch_member(user):
            if user in left:
                raise failure(discord.NotFound, 404)
            return await member(user)
        slowed(guild, slow, lambda: left.append(20))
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
    ({'bot': True, 'fri': True}, 'member changed'),
    ({'fri': True}, 'check failed: Forbidden'),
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
            if user == 99 and 'fri' in broken:
                raise failure()  # Fri's own answer is the first in, the author's the first to count.
            await asyncio.sleep(0.02)
            return SimpleNamespace(id=user, bot='bot' in broken)
        guild.fetch_channel, guild.fetch_roles, guild.fetch_member = fetch_channel, fetch_roles, fetch_member
        assert not await ping.invitation.current(check_evidence=False)
        assert ping.invitation.refusal == reason and not leftover()
        await ping.fri.close()
    asyncio.run(scenario())


def ask(w, text='fri hi'):
    return w.fri.talk(123, GENERAL, 20, text, 'public', event=w.message(GENERAL, text))


@pytest.mark.parametrize('lost', [False, True])
def test_a_role_lost_while_the_gate_looks_up_the_channel_never_reaches_the_model(monkeypatch, tmp_path, lost):
    async def scenario():
        w = world(monkeypatch, tmp_path)
        w.fri.chat_once = MethodType(Fri.chat_once, w.fri)
        guild, sent = w.channels[GENERAL].guild, []
        real, channel = model(sent, GENERAL, 'hi'), by_roles(w.channels[GENERAL])

        async def fetch_channel(_):
            return channel

        async def respond(text, context, ready=None):
            guild.fetch_channel = fetch_channel
            slowed(guild, 'fetch_channel', lambda: lose_role(guild) if lost else None)
            return await real.respond(text, context, ready=ready)
        w.fri.chat = SimpleNamespace(respond=respond)
        try:
            with pytest.raises(GateClosed) if lost else contextlib.nullcontext():
                await ask(w)
            assert bool(sent) is not lost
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


@pytest.mark.parametrize('slow', [('fetch_channel', GENERAL), ('fetch_roles',)], ids=['another channel', 'roles'])
@pytest.mark.parametrize('closes', [False, True])
def test_a_channel_closed_while_the_recheck_waits_for_another_answer_is_dropped(monkeypatch, tmp_path, slow, closes):
    async def scenario():
        w = world(monkeypatch, tmp_path)
        actions, lost = Actions(w.fri.agent, 20, GENERAL, True), GAMING if len(slow) == 2 else GENERAL
        actions.sources = {str(GENERAL), str(GAMING)}
        assert sorted(actions.sources)[0] == str(GENERAL)  # The first it asks about.
        slowed(w.channels[GENERAL].guild, slow[0], lambda: lose(w, lost) if closes else None, *slow[1:])
        try:
            left = set(await actions.channels(fresh=True, around=True))
            assert actions.sources - left == ({str(lost)} if closes else set())
        finally:
            await w.fri.close()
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
    vars(guild.fetch_channel).get('real', guild.fetch_channel).side_effect = lambda asked: closed if asked == cid else w.channels[asked]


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
