"""A realistic public chat turn, ten people in view, on the real embedded controller (its own SQLite file and FastAPI
app, called in process): Discord and the model are stubbed and instant, so what is measured is Fri's own work before
the model, and what that work asks of the controller, the disk and Discord."""
import asyncio
import contextlib
import datetime as dt
import fcntl
import itertools
import json
import logging
import re
import sqlite3
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import discord

from fri.fri import Fri
from fri.fri_agent import Agent
from fri.fri_chat import Chat, ChatResult
from fri.fri_errors import GateClosed
from fri.state.embed import (
    Controller,  # The real one: conftest swaps the module's name, not this import.
)

GUILD, CHANNEL, BOT, SPEAKER = 123456789012345678, 223456789012345678, 323456789012345678, 423456789012345678
PEOPLE = [SPEAKER + 1000 + i for i in range(9)]  # With the speaker, ten distinct participants.
TOKENS = {'GENE_RUNTIME_TOKEN': 'r' * 32, 'GENE_FRI_TOKEN': 'f' * 32}
READS = ('/chat/context', '/agent/state', '/agent/context', '/agent/contexts', '/status', '/controls/recent',
         '/controls/catalog', '/chat/memory/search', '/agent/memory/lore/list', '/agent/memory/self_model/list')
WRITES = {sqlite3.SQLITE_INSERT, sqlite3.SQLITE_UPDATE, sqlite3.SQLITE_DELETE}
ids = itertools.count(1)


def snowflake(seconds_ago):
    return discord.utils.time_snowflake(dt.datetime.now(dt.timezone.utc) - dt.timedelta(seconds=seconds_ago)) + next(ids)


class World:
    """What the turn touched: controller calls, SQLite writes by endpoint, flock calls, Discord REST reads."""

    def __init__(self):
        self.calls, self.turn_calls, self.writes, self.flocks, self.history, self.fetches = [], [], [], 0, 0, []
        self.path = ''


def message(author, text, age):
    return Mock(spec=discord.Message, id=snowflake(age), content=text, webhook_id=None, edited_at=None, embeds=[],
                attachments=[], reference=None, mentions=[], author=SimpleNamespace(
                    id=author, bot=False, display_name=f'member{author % 1000}'), type=discord.MessageType.default)


@contextlib.asynccontextmanager
async def running(tmp_path, monkeypatch, world):
    env = {'GENE_DB': str(tmp_path / 'state' / 'state.sqlite3'), 'FRI_DATA': str(tmp_path / 'data'),
           'GENE_GUILD_ID': str(GUILD), 'GENE_OWNER_ID': str(SPEAKER + 1), 'GENE_WORKSHOP_CHANNEL_ID': str(CHANNEL),
           'FRI_CHANNEL_IDS': str(CHANNEL), 'FRI_CONTROLLER_LISTEN': '127.0.0.1:0', **TOKENS}
    for key in ('GENE_GUILD_ID', 'GENE_OWNER_ID', 'GENE_WORKSHOP_CHANNEL_ID', 'GENE_FRI_TOKEN'):
        monkeypatch.setenv(key, env[key])
    (tmp_path / 'data').mkdir()
    fri = Fri(env=env, jpcall=False)
    fri._connection.user = SimpleNamespace(id=BOT, display_name='Fri', bot=True, name='fri')
    fri.controller = await Controller.start(env)
    fri.url = fri.controller.url
    real_connect = sqlite3.connect

    def connect(*args, **kwargs):  # Every controller connection reports its write statements, by the endpoint asked.
        db = real_connect(*args, **kwargs)
        db.set_authorizer(lambda action, *args: world.writes.append((world.path, action, args[0])) or sqlite3.SQLITE_OK
                          if action in WRITES else sqlite3.SQLITE_OK)
        return db
    monkeypatch.setattr(sqlite3, 'connect', connect)
    real_flock, real_api = fcntl.flock, fri.api

    def flock(*args):
        world.flocks += 1
        return real_flock(*args)
    monkeypatch.setattr(fcntl, 'flock', flock)

    async def api(method, path, payload=None):
        world.path = path
        world.calls.append((method, path))
        return await real_api(method, path, payload)
    fri.api = api
    try:
        yield fri
    finally:
        await fri.close()
        await fri.controller.stop()


def discord_side(fri, world, speaker_post):
    """A guild whose one channel everyone can read, with REST reads counted."""
    everyone = SimpleNamespace(view_channel=True, read_message_history=True, add_reactions=True)
    guild = SimpleNamespace(id=GUILD, default_role=object(), me=SimpleNamespace(id=BOT), fetch_roles=AsyncMock(return_value=[]))
    channel = Mock(spec=discord.TextChannel, id=CHANNEL, guild=guild, parent_id=None, name='chat')
    channel.permissions_for = lambda _: everyone
    channel.is_nsfw = lambda: False
    guild.fetch_channel = AsyncMock(return_value=channel)

    async def history(**kwargs):
        world.history += 1
        return
        yield

    async def fetch(identifier):
        world.fetches.append(identifier)
        return speaker_post
    channel.history, channel.fetch_message = history, fetch
    fri.get_channel = lambda identifier: channel if int(identifier) == CHANNEL else None
    fri.get_guild = lambda identifier: guild
    return channel, guild


async def prepared(tmp_path, monkeypatch, world):
    ready = running(tmp_path, monkeypatch, world)
    fri = await ready.__aenter__()
    agent = fri.agent = Agent(fri)
    await agent.start(background=False)
    await fri.api('POST', '/agent/settings', {'changes': {'enabled': True}, 'version': agent.state['version'],
                                              'user_id': str(SPEAKER + 1), 'guild_id': str(GUILD)})
    agent.state = await fri.api('GET', '/agent/state')
    return ready, fri, agent


def test_a_ten_person_turn_stays_light(tmp_path, monkeypatch, caplog):
    world = World()

    async def go():
        ready, fri, agent = await prepared(tmp_path, monkeypatch, world)
        try:
            post = message(SPEAKER, 'fri what do you think', 0)
            channel, guild = discord_side(fri, world, post)
            agent.member = AsyncMock(return_value=SimpleNamespace(id=SPEAKER))
            agent.recent[CHANNEL].extend(
                {'id': str(snowflake(300-i*10)), 'user_id': str(person), 'name': f'member{person % 1000}',
                 'text': 'talking about the show', 'at': time.time(), 'revision': 0, 'gene_error': False}
                for i, person in enumerate([*PEOPLE, SPEAKER]))
            # Fri's own earlier reply, which drew on two members' words.
            agent.recent[CHANNEL].append({'id': str(snowflake(5)), 'user_id': str(BOT), 'name': 'Fri', 'text': 'sure',
                'at': time.time(), 'gene_error': False, 'fri': True,
                'provenance': [{'user_id': str(PEOPLE[0]), 'revision': 0}, {'user_id': str(PEOPLE[1]), 'revision': 0}]})
            post.channel, post.guild = channel, guild
            asked = []

            async def respond(self, text, context, *, ready=None):
                await ready()  # The last checks each request is cleared by, as Chat.respond runs them.
                asked.append(time.monotonic())
                return ChatResult(status='completed', reply='no idea', response_kind='reply')
            monkeypatch.setattr(Chat, 'respond', respond)
            agent.arrived[post.id] = time.time()

            async def typing(stage):
                return True
            world.calls.clear()
            world.flocks = world.history = 0
            world.writes.clear()
            began = time.monotonic()
            with caplog.at_level(logging.INFO, logger='fri'):
                result = await fri.talk(GUILD, CHANNEL, SPEAKER, post.content, 'public', event=post, typing=typing)
            await asyncio.gather(*fri.usage_deliveries)  # Its usage receipt goes off in the background.
            turn, world.turn_calls = list(world.writes), list(world.calls)
            world.writes.clear()
            world.path = ''
            for method, path, body in (('GET', '/agent/state', None), ('GET', '/status', None), ('GET', '/controls/catalog', None),
                                       ('POST', '/agent/context', {'guild_id': str(GUILD), 'user_id': str(PEOPLE[0]),
                                                                    'channel_id': str(CHANNEL)}),
                                      ('POST', '/chat/memory/search', {'guild_id': str(GUILD), 'user_id': str(SPEAKER), 'channel_id': str(CHANNEL),
                                                                       'conversation_id': f'public:{CHANNEL}', 'query': 'show'}),
                                      *(('POST', f'/agent/memory/{kind}/list', {'guild_id': str(GUILD), 'user_id': str(SPEAKER+1)})
                                        for kind in ('lore', 'self_model'))):
                started = time.monotonic()
                await fri.api(method, path, body)  # The read endpoints the turn doesn't reach itself.
                assert path not in READS[-3:] or time.monotonic()-started < 0.25
            return result, (asked[0]-began)*1000, turn + world.writes
        finally:
            await ready.__aexit__(None, None, None)
    result, pre_llm, writes = asyncio.run(go())
    print(f'pre-model work with ten participants: {pre_llm:.1f} ms; calls: {world.turn_calls}')
    assert result.status == 'completed'
    assert pre_llm < 250
    assert not [w for w in writes if w[0] in READS]
    assert world.turn_calls.count(('POST', '/agent/contexts')) == 1 and ('POST', '/agent/context') not in world.turn_calls
    assert world.flocks == 0
    assert world.history == 0
    assert world.fetches == []
    lines = [r.getMessage() for r in caplog.records if r.getMessage().startswith('Turn timing')]
    assert len(lines) == 1 and re.fullmatch(
        r'Turn timing: pre_llm=[\d.]+ms llm_ttft=[\d.]+ms llm_total=[\d.]+ms total=[\d.]+ms', lines[0])


def photo(author, age, text=''):
    return Mock(spec=discord.Message, id=snowflake(age), content=text, webhook_id=None, edited_at=None, embeds=[],
                attachments=[SimpleNamespace(url='https://cdn.discordapp.com/attachments/1/1/a.png', content_type='image/png',
                                             size=100, width=10, height=10, is_spoiler=lambda: False)],
                author=SimpleNamespace(id=author, bot=False), channel=SimpleNamespace(id=CHANNEL))


def caption_with(recent, before):
    """select_source for a caption, with the channel's live view `recent`; Discord's one read, if it was made."""
    from fri.fri_images import select_source
    event = message(SPEAKER, 'is this a dog', 0)
    reads = []

    async def history(**kwargs):
        reads.append(kwargs)
        yield before
    event.channel = SimpleNamespace(id=CHANNEL, history=history)
    return asyncio.run(select_source(event, recent)), reads


def row(post, text=''):
    return {'id': str(post.id), 'user_id': str(post.author.id), 'text': text, 'at': time.time(), 'gene_error': False,
            **({'attachments': [{}]} if post.attachments else {})}


def test_text_only_turns_skip_discord_and_photo_captions_still_pair():
    upload = photo(SPEAKER, 5)
    before, after = message(PEOPLE[0], 'anyone watching', 8), message(PEOPLE[0], 'same', 3)
    # The live view's newest line is another member's: no photo to pair, so Discord isn't asked.
    assert caption_with([row(upload), row(after, 'same')], upload) == (None, [])
    # The newest is their own uncaptioned photo a few seconds back: Discord's own copy of it is read and paired.
    paired, reads = caption_with([row(before, 'anyone watching'), row(upload)], upload)
    assert paired is upload and len(reads) == 1 and reads[0]['limit'] == 1
    # Their own photo, but over a minute back, or captioned: nothing to pair.
    assert caption_with([row(photo(SPEAKER, 90))], upload) == (None, [])
    assert caption_with([row(photo(SPEAKER, 5, 'look'), 'look')], upload) == (None, [])
    # An empty view (a cold start, a DM) asks Discord as it always did.
    paired, reads = caption_with([], upload)
    assert paired is upload and len(reads) == 1



def a_turn(tmp_path, monkeypatch, world, setup, *, caption=False):
    """One plain reply to the speaker's message, `setup(fri, agent, post, channel)` run first: what talk raised, if it did."""
    async def go():
        ready, fri, agent = await prepared(tmp_path, monkeypatch, world)
        try:
            post = message(SPEAKER, 'is this a dog' if caption else 'fri what do you think', 0)
            channel, guild = discord_side(fri, world, post)
            agent.member = AsyncMock(return_value=SimpleNamespace(id=SPEAKER))
            agent.recent[CHANNEL].append(row(message(PEOPLE[0], 'anyone watching', 3), 'anyone watching'))
            post.channel, post.guild = channel, guild
            agent.arrived[post.id] = time.time()
            monkeypatch.setattr(Chat, 'respond', AsyncMock(return_value=ChatResult(
                status='completed', reply='a dog', response_kind='reply')))

            async def typing(stage):
                return True
            await setup(fri, agent, post, channel)
            try:
                await fri.talk(GUILD, CHANNEL, SPEAKER, post.content, 'public', event=post, typing=typing)
            except Exception as exc:  # What follows isn't this test's business.
                return exc
        finally:
            await ready.__aexit__(None, None, None)
    return asyncio.run(go())


def test_an_opted_out_speakers_caption_still_looks_up_their_photo(tmp_path, monkeypatch):
    """Their uncaptioned photos never reach the live view, so a view with someone else's line on top proves nothing."""
    reads = []

    async def setup(fri, agent, post, channel, opted_out=True):
        if opted_out:
            await fri.api('POST', '/chat/memory/control', {
                'guild_id': str(GUILD), 'user_id': str(SPEAKER), 'channel_id': str(CHANNEL),
                'conversation_id': f'public:{CHANNEL}', 'action': 'disable'})

        async def history(**kwargs):
            reads.append(kwargs)
            yield photo(SPEAKER, 5)
        channel.history = history
    for tag, opted_out in (('off', True), ('on', False)):
        reads.clear()
        (tmp_path / tag).mkdir()
        a_turn(tmp_path / tag, monkeypatch, World(), lambda *a: setup(*a, opted_out=opted_out), caption=True)
        assert [r['limit'] for r in reads] == ([1] if opted_out else [])  # With memory on, the view shows nothing to pair.


def test_the_gateways_copy_stands_in_for_the_refetch_only_while_untouched(tmp_path, monkeypatch):
    """as_read(after_admit=True): the first check after admission trusts a fresh, untouched message; later ones refetch."""
    cases = {'fresh': lambda a, p: None,
             'old': lambda a, p: a.arrived.__setitem__(p.id, time.time()-3),
             'edited': lambda a, p: a.withdrawn.__setitem__(str(p.id), time.time()+1),
             'deleted': lambda a, p: a.unsent.__setitem__(p.id, time.monotonic())}
    for tag, change in cases.items():
        world = World()
        (tmp_path / tag).mkdir()

        async def setup(fri, agent, post, channel):
            change(agent, post)
        outcome = a_turn(tmp_path / tag, monkeypatch, world, setup)
        assert bool(world.fetches) == (tag in ('old', 'edited')), tag
        assert isinstance(outcome, GateClosed) == (tag == 'deleted'), tag


def test_the_meme_status_read_follows_the_file(tmp_path):
    from fri.fri_memes import Memes
    agent = SimpleNamespace(fri=SimpleNamespace(data=tmp_path), state={'meme_channels': []}, config={
        'enabled': True, 'meme_enabled': True, 'meme_model': 'm', 'meme_effort': 'low', 'meme_interval_minutes': 5})
    memes = Memes(agent)
    assert memes.status()['next_check'] == 0
    with memes.state() as state:
        state['next_check'] = 7  # Its own write drops what was kept.
    assert memes.status()['next_check'] == 7
    memes.path.write_text(json.dumps({**json.loads(memes.path.read_text()), 'next_check': 12345}))  # Another process's.
    assert memes.status()['next_check'] == 12345
