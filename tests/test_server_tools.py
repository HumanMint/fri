"""The server look, threads, polls and pins: real discord.py objects and permission rules, a recorded transport, made-up data."""

import asyncio
import hashlib
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import discord
import httpx
import pytest
from discord.state import ConnectionState
from test_friend_memory import run as in_a_turn
from test_tool_executor import act, said, scripted, talk

from fri import fri_eval, fri_server, fri_server_eval
from fri.agent.tools import TOOLS
from fri.agent.tools.schema import claude_tools, openai_tools, validate_args
from fri.fri_actions import Actions
from fri.fri_chat import ChatResult
from fri.fri_links import link_posts
from fri.fri_outcomes import fallback, receipt, unrecorded

GUILD, HERE, MEMBER, BOT, OWNER, ASK, POST = 444, 555, 101, 99, 7, 1300000000000000001, 1300000000000000002
P = discord.Permissions
BASE = P(view_channel=True, read_message_history=True, send_messages=True, send_messages_in_threads=True)
MAKING = P(create_public_threads=True, create_polls=True, pin_messages=True)
SECRET = 'zebra'  # In the name of everything not everyone can see.
POLL = {'kind': 'make_poll', 'question': 'food friday?', 'answers': 'pizza\nsushi', 'hours': 24, 'multiple': False}
THREAD, PIN = {'kind': 'open_thread', 'title': 'raid planning'}, {'kind': 'pin_message'}
TEXTS = {'make_poll': 'fri make a poll, pizza or sushi', 'open_thread': 'fri open a thread for the raid', 'pin_message': 'fri pin this'}
EACH = pytest.mark.parametrize('action', [POLL, THREAD, PIN], ids=lambda action: action['kind'])


def user(uid, bot=False):
    return {'id': str(uid), 'username': f'user{uid}', 'global_name': None, 'discriminator': '0', 'avatar': None, 'bot': bot}


def role(rid, name, rights=P.none(), position=1, **extra):
    return {'id': str(rid), 'name': name, 'permissions': str(rights.value), 'position': position, 'color': 0, 'hoist': False,
            'managed': False, 'mentionable': False, 'flags': 0, **extra}


def rule(target, allow=P.none(), deny=P.none(), member=False):
    return {'id': str(target), 'type': int(member), 'allow': str(allow.value), 'deny': str(deny.value)}


SEE, CLIENT = P(view_channel=True), httpx.AsyncClient
SETUP = [
    {'id': '10', 'type': 4, 'name': 'games', 'position': 1}, {'id': '11', 'type': 4, 'name': f'{SECRET} staff', 'position': 0,
                                                             'permission_overwrites': [rule(GUILD, deny=SEE)]},
    {'id': str(HERE), 'type': 0, 'name': 'general', 'position': 0}, {'id': '12', 'type': 0, 'name': 'raids', 'position': 1, 'parent_id': '10'},
    {'id': '13', 'type': 0, 'name': f'{SECRET}-notes', 'position': 2, 'parent_id': '11',
     'permission_overwrites': [rule(GUILD, deny=SEE), rule(2, allow=SEE), rule(MEMBER, allow=SEE, member=True)]},
    {'id': '14', 'type': 0, 'name': f'{SECRET}-not-for-guests', 'position': 3, 'permission_overwrites': [rule(3, deny=SEE)]},
    {'id': '15', 'type': 0, 'name': 'lost', 'position': 4, 'parent_id': '11'}, {'id': '16', 'type': 2, 'name': 'hangout', 'position': 0}]
ROLES = [role(2, 'Mods', P(kick_members=True), 3, hoist=True), role(3, f'{SECRET} guests', position=2),
         role(4, 'Admins', P(administrator=True), 4, mentionable=True)]


class World:
    """One server as Discord has it, the message that asks, and what is sent."""

    def __init__(self, monkeypatch, text='fri hi', *, member=BASE | MAKING, bot=BASE | MAKING, everyone=P.none(), user_id=MEMBER,
                 roles=(), channels=None, public=True, thread=None, locked=False, reply_to=None, answer=None, dm=False):
        state = self.state = ConnectionState(dispatch=lambda *a, **k: None, handlers={}, hooks={}, http=MagicMock(), intents=discord.Intents.none())
        state.user = discord.ClientUser(state=state, data={**user(BOT, True), 'verified': True, 'mfa_enabled': False})
        roles = [role(GUILD, '@everyone', everyone, 0), role(20, f'{SECRET} asker', member), role(21, f'{SECRET} fri', bot), *roles]
        data = {'id': str(GUILD), 'name': 'g', 'roles': roles, 'channels': [], 'members': [], 'owner_id': '1', 'verification_level': 1,
                'default_message_notifications': 0, 'explicit_content_filter': 0, 'mfa_level': 0}
        guild = self.guild = discord.Guild(state=state, data={**data, 'roles': roles[:1]})  # The cache knows no role but one: never enough.
        state._add_guild(guild)
        fresh = discord.Guild(state=state, data=data)
        made = {c.id: c for c in (self.channel(row) for row in channels or [{'id': str(HERE), 'type': 0, 'name': 'general', 'position': 0}])}
        here = made.get(HERE)
        if thread:
            here = discord.Thread(guild=guild, state=state, data={'id': '777', 'parent_id': str(HERE), 'owner_id': '1', 'name': 't', 'type': thread,
                'message_count': 1, 'member_count': 1, 'thread_metadata': {'archived': False, 'locked': locked, 'auto_archive_duration': 60,
                                                                          'archive_timestamp': '2026-12-01T00:00:00+00:00'}})
            made[777] = here
        self.sent, self.answer, self.posts, self.edit = [], answer or (lambda request: httpx.Response(200, json={'id': '888'})), {}, lambda: None
        self.place = dm_channel() if dm else here
        self.event = self.say(ASK, user_id, text, reply_to)
        self.posts[ASK], self.posts[POST] = self.say(ASK, user_id, text, reply_to), self.say(POST, 202, 'the ip')

        async def fetch_message(number):
            self.edit()
            if number not in self.posts:
                raise discord.NotFound(SimpleNamespace(status=404, reason='gone'), 'gone')
            return self.posts[number]
        monkeypatch.setattr(type(self.place), 'fetch_message', lambda _, number: fetch_message(number), raising=False)
        monkeypatch.setattr(discord.Guild, 'fetch_roles', AsyncMock(return_value=fresh.roles))
        monkeypatch.setattr(discord.Guild, 'fetch_channels', AsyncMock(return_value=list(made.values())))
        members = {user_id: 20, BOT: 21}
        monkeypatch.setattr(discord.Guild, 'fetch_member', AsyncMock(side_effect=lambda uid: discord.Member(state=state, guild=guild, data={
            'user': user(uid), 'roles': [str(members[uid])], 'joined_at': None, 'deaf': False, 'mute': False, 'flags': 0})))

        def transport(request):
            self.sent.append((request.method, request.url.path, json.loads(request.content or 'null')))
            return self.answer(request)
        monkeypatch.setattr(fri_server.httpx, 'AsyncClient', lambda **options: CLIENT(**options, transport=httpx.MockTransport(transport)))
        fri_server.DONE.clear()
        self.agent = SimpleNamespace(allowed=lambda channel: True, config={'enabled': True}, unsent={}, withdrawn={})
        self.fri = SimpleNamespace(guild_id=GUILD, owner_id=OWNER, user=SimpleNamespace(id=BOT), agent=self.agent, get_guild=lambda _: guild,
            fetch_guild=AsyncMock(return_value=fresh), fetch_channel=AsyncMock(side_effect=lambda number: made[number]),
            http=SimpleNamespace(token='synthetic'), api=AsyncMock(return_value={'revision': 0}))
        self.actions = SimpleNamespace(fri=self.fri, agent=self.agent, event=self.event, user=user_id, guild=GUILD, public=public and not dm,
            owner=user_id == OWNER and dm, message=text, scope={}, revision=0, conversation={}, private_evidence=False, ambient=False,
            invitation=None)

    def channel(self, row):
        kind, _ = discord.channel._guild_channel_factory(row['type'])
        return kind(state=self.state, guild=self.guild, data={'permission_overwrites': [], 'nsfw': False, 'parent_id': None, 'bitrate': 1,
                                                              'user_limit': 0, **row})

    def say(self, number, author, text, reply_to=None, **extra):
        data = {'id': str(number), 'channel_id': str(self.place.id), 'type': 19 if reply_to else 0, 'content': text, 'author': user(author),
                'timestamp': '2026-12-31T11:33:00+00:00', 'edited_timestamp': None, 'tts': False, 'mention_everyone': False, 'mentions': [],
                'mention_roles': [], 'attachments': [], 'embeds': [], 'pinned': False, **extra}
        if reply_to:
            data['message_reference'] = {'message_id': str(reply_to), 'channel_id': str(self.place.id), 'guild_id': str(GUILD)}
        return discord.Message(state=self.state, channel=self.place, data=data)

    def run(self, action):
        return asyncio.run(fri_server.execute(self.actions, action))


def dm_channel():
    channel = MagicMock(spec=discord.DMChannel)
    channel.id, channel.guild = 666, None
    return channel


def ask(monkeypatch, action, **options):
    options.setdefault('reply_to', POST if action is PIN else None)
    options.setdefault('text', TEXTS[action['kind']])
    return World(monkeypatch, **options)


def test_each_is_made_once_in_the_channel_asked_in_and_the_receipt_links_it(monkeypatch):
    world = ask(monkeypatch, POLL)
    assert world.run(POLL) == {'kind': 'make_poll', 'url': f'https://discord.com/channels/{GUILD}/{HERE}/888'}
    (method, path, sent), = world.sent
    assert (method, path) == ('POST', f'/api/v10/channels/{HERE}/messages')
    assert sent['poll'] == {'question': {'text': 'food friday?'}, 'duration': 24, 'allow_multiselect': False,
                            'answers': [{'poll_media': {'text': 'pizza'}}, {'poll_media': {'text': 'sushi'}}]}
    assert sent['allowed_mentions'] == {'parse': []} and sent['enforce_nonce'] and sent['nonce'] == str(ASK)
    assert sent['message_reference']['message_id'] == str(ASK) and sent['message_reference']['fail_if_not_exists']
    world = ask(monkeypatch, THREAD)
    assert world.run(THREAD) == {'kind': 'open_thread', 'url': f'https://discord.com/channels/{GUILD}/888'}
    assert world.sent == [('POST', f'/api/v10/channels/{HERE}/messages/{ASK}/threads', {'name': 'raid planning'})]
    world = ask(monkeypatch, PIN, answer=lambda request: httpx.Response(204))
    assert world.run(PIN) == {'kind': 'pin_message', 'url': f'https://discord.com/channels/{GUILD}/{HERE}/{POST}'}
    assert world.sent == [('PUT', f'/api/v10/channels/{HERE}/messages/pins/{POST}', None)]


@EACH
def test_a_missing_right_is_named_whoever_lacks_it(monkeypatch, action):
    right = {'make_poll': 'Create Polls', 'open_thread': 'Create Public Threads', 'pin_message': 'Pin Messages'}[action['kind']]
    for options, who in (({'member': BASE}, 'you'), ({'bot': BASE}, 'i')):
        world = ask(monkeypatch, action, **options)
        assert world.run(action) == {'blocked': f'{who} need {right} here. Nothing was made.'} and not world.sent


def test_a_right_the_channel_takes_away_counts_as_missing(monkeypatch):
    channels = [{'id': str(HERE), 'type': 0, 'name': 'general', 'position': 0, 'permission_overwrites': [rule(21, deny=P(send_messages=True))]}]
    world = ask(monkeypatch, POLL, channels=channels)
    assert world.run(POLL)['blocked'].startswith('i need Send Messages') and not world.sent


def test_in_a_thread_a_poll_needs_the_right_to_send_there(monkeypatch):
    world = ask(monkeypatch, POLL, thread=11, bot=BASE & ~P(send_messages_in_threads=True) | MAKING)
    assert world.run(POLL) == {'blocked': 'i need Send Messages in Threads here. Nothing was made.'}
    world = ask(monkeypatch, POLL, thread=11, member=BASE & ~P(send_messages=True) | MAKING)
    assert world.run(POLL)['url'].endswith('/777/888')
    assert set(fri_server.available(world.actions)) == {'server_look', 'make_poll', 'pin_message'}  # No thread in a thread.
    assert set(fri_server.available(ask(monkeypatch, POLL, thread=12).actions)) == {'server_look'}  # A private one.


@pytest.mark.parametrize('action', [POLL, PIN], ids=lambda action: action['kind'])
def test_in_a_locked_thread_only_a_member_who_may_manage_threads_gets_one(monkeypatch, action):
    options = {'thread': 11, 'locked': True, 'bot': P(administrator=True)}
    world = ask(monkeypatch, action, **options)
    assert world.run(action) == {'blocked': 'you need Manage Threads here. Nothing was made.'} and not world.sent
    world = ask(monkeypatch, action, **options, member=BASE | MAKING | P(manage_threads=True))
    assert 'url' in world.run(action) and len(world.sent) == 1


def test_only_where_fri_may_chat(monkeypatch):
    world = ask(monkeypatch, POLL)
    world.agent.allowed = lambda channel: False
    assert set(fri_server.available(world.actions)) == {'server_look'} and 'blocked' in world.run(POLL)
    answers = iter([True, False])  # Taken off the list while the rights were read.
    world.agent.allowed = lambda channel: next(answers)
    assert world.run(POLL) == {'blocked': 'i can’t chat in this channel. Nothing was made.'} and not world.sent
    world = ask(monkeypatch, POLL)
    world.actions.ambient = True
    assert fri_server.available(world.actions) == {}
    world.actions.ambient, world.actions.invitation = False, SimpleNamespace(outside=True)
    assert fri_server.available(world.actions) == {}


@EACH
def test_an_edited_or_deleted_request_makes_nothing(monkeypatch, action):
    def edited(world):
        world.posts[ASK] = world.say(ASK, MEMBER, 'fri never mind')

    def deleted(world):
        del world.posts[ASK]

    def edited_late(world):  # Heard of only through the gateway, after the request was fetched.
        world.fri.fetch_channel.side_effect = lambda number, found=world.fri.fetch_channel.side_effect: (
            world.agent.withdrawn.update({str(ASK): 1}), found(number))[1]

    def deleted_late(world):
        world.fri.fetch_channel.side_effect = lambda number, found=world.fri.fetch_channel.side_effect: (
            world.agent.unsent.update({ASK: 1}), found(number))[1]
    for change in (edited, deleted, edited_late, deleted_late):
        world = ask(monkeypatch, action)
        change(world)
        assert world.run(action) == {'blocked': fri_server.CHANGED} and not world.sent, change.__name__


def lost(request):
    raise httpx.ReadTimeout('no answer')


@EACH
@pytest.mark.parametrize('answer', [lost, lambda request: httpx.Response(502, text='bad gateway'),
                                    lambda request: httpx.Response(200, text='cut off')], ids=['timeout', '502', 'unreadable'])
def test_after_a_lost_answer_it_is_uncertain_and_never_sent_again(monkeypatch, action, answer):
    if action is PIN and answer is not lost and answer(None).is_success:
        return  # A pin's success has nothing in it to read.
    world = ask(monkeypatch, action, answer=answer)
    first = world.run(action)
    assert receipt(action['kind'], first)['outcome'] == 'uncertain'
    world.answer = lambda request: httpx.Response(200, json={'id': '1'})
    assert 'had its try' in world.run(action)['blocked'] and len(world.sent) == 1
    assert 'not sure that went through' in fallback([receipt(action['kind'], first)])


def test_a_refusal_by_discord_is_a_failure_with_its_reason(monkeypatch):
    world = ask(monkeypatch, PIN, answer=lambda request: httpx.Response(400, json={'code': 30003, 'message': 'Maximum number of pins reached'}))
    assert world.run(PIN) == {'error': 'Discord refused it: Maximum number of pins reached. Nothing was made.'}


def test_a_check_discord_does_not_answer_makes_nothing(monkeypatch):
    world = ask(monkeypatch, POLL)
    world.fri.fetch_channel.side_effect = discord.DiscordServerError(SimpleNamespace(status=500, reason='x'), 'x')
    assert world.run(POLL) == {'error': 'Discord did not answer a check. Nothing was made.'} and not world.sent


def test_one_message_gets_one_of_the_three(monkeypatch):
    world = ask(monkeypatch, POLL, text='fri make a poll and open a thread')
    assert 'url' in world.run(POLL) and 'had its try' in world.run(THREAD)['blocked'] and len(world.sent) == 1


@pytest.mark.parametrize('text', ['fri we should pick a game sometime', '> fri make a poll\nlol what is this', '>>> hey\nfri make a poll',
                                  'fri what does this do ```make a poll```', 'fri what does `make a poll` do'])
def test_only_the_members_own_words_ask(monkeypatch, text):
    world = ask(monkeypatch, POLL, text=text)
    assert world.run(POLL)['blocked'].startswith('Their own current message') and not world.sent


def test_a_pin_takes_the_replied_to_or_linked_post_and_no_other(monkeypatch):
    link = f'https://discord.com/channels/{GUILD}/%s/{POST}'
    assert ask(monkeypatch, PIN, reply_to=None, text='fri pin '+link % HERE).run(PIN)['url'] == link % HERE
    for text in ('fri pin that', 'fri pin '+link % 12):  # The second is another channel's.
        world = ask(monkeypatch, PIN, reply_to=None, text=text)
        assert world.run(PIN)['blocked'].startswith('Reply to the message') and not world.sent
    world = ask(monkeypatch, PIN)
    del world.posts[POST]
    assert world.run(PIN)['blocked'].startswith('That message is gone') and not world.sent
    world.posts[POST] = world.say(POST, 202, 'the ip', pinned=True)
    assert world.run(PIN)['blocked'] == 'That message is already pinned.' and not world.sent


@pytest.mark.parametrize('change,fits', [
    ({'question': 'q'*300}, True), ({'question': 'q'*301}, False), ({'question': ' '}, False), ({'question': '😀'*151}, False),
    ({'answers': '\n'.join(map(str, range(10)))}, True), ({'answers': '\n'.join(map(str, range(11)))}, False),
    ({'answers': 'only one'}, False), ({'answers': 'Same\nsame'}, False), ({'answers': 'a'*55+'\nb'}, True), ({'answers': 'a'*56+'\nb'}, False),
    ({'hours': 768}, True), ({'hours': 769}, False), ({'hours': 0}, False)])
def test_a_poll_keeps_discords_limits(monkeypatch, change, fits):
    world, action = ask(monkeypatch, POLL), {**POLL, **change}
    validate_args(TOOLS['make_poll'], {k: v for k, v in action.items() if k != 'kind'}, {})  # Refused as a step it can fix, not as unreadable.
    assert ('url' in world.run(action)) is fits and len(world.sent) == fits


def test_a_thread_title_keeps_discords_limit(monkeypatch):
    assert 'url' in ask(monkeypatch, THREAD).run({**THREAD, 'title': 't'*100})
    world = ask(monkeypatch, THREAD)
    assert '1 to 100 characters' in world.run({**THREAD, 'title': 't'*101})['blocked'] and not world.sent


def test_elsewhere_a_look_names_nothing_hidden_nor_counts_it(monkeypatch):
    for options in ({}, {'public': False}, {'user_id': OWNER}):  # A channel, a member's DM, the owner in a channel.
        world = World(monkeypatch, channels=SETUP, roles=ROLES, everyone=BASE, **options)
        found = world.run({'kind': 'server_look'})
        assert found == {'kind': 'server_look', 'covers': 'only what everyone in the server can see', 'roles_highest_first': ['Admins', 'Mods'],
                         'channels': [{'name': 'general', 'type': 'text'}, {'name': 'hangout', 'type': 'voice'}, {'name': 'lost', 'type': 'text'},
                                      {'name': 'games', 'type': 'category'}, {'name': 'raids', 'type': 'text', 'category': 'games'}]}
        assert not world.actions.private_evidence


def test_a_cut_outside_the_owners_dm_counts_only_what_everyone_sees(monkeypatch):
    many = [{'id': str(1000+n), 'type': 0, 'name': f'open-{n:03}-'+'x'*60, 'position': n} for n in range(200)]
    shut = [{**row, 'id': str(int(row['id'])+1000), 'name': SECRET, 'permission_overwrites': [rule(GUILD, deny=SEE)]} for row in many]
    found = World(monkeypatch, channels=[SETUP[2], *many, *shut], everyone=BASE).run({'kind': 'server_look'})
    shown = len(found['channels'])
    assert 50 < shown < 201 and found['cut'] == f'Not shown: {201-shown} more channels, 0 more roles.'
    assert len(json.dumps(found)) < 16000 and SECRET not in json.dumps(found)


def test_the_owners_dm_sees_who_sees_what_and_the_turn_can_write_nothing_after(monkeypatch):
    world = World(monkeypatch, channels=SETUP, roles=ROLES, everyone=BASE, member=ADMIN, user_id=OWNER, dm=True)
    found = world.run({'kind': 'server_look'})
    rows = {row['name']: row for row in found['channels']}
    assert rows['general']['seen_by'] == 'everyone' and rows['general']['everyone_can_post']
    assert rows[f'{SECRET}-notes']['seen_by'] == {'only': ['Admins', 'Mods', f'{SECRET} asker', f'<@{MEMBER}>']}
    assert rows[f'{SECRET}-not-for-guests']['seen_by'] == {'everyone_except': [f'{SECRET} guests']}
    assert rows['lost']['category'] == f'{SECRET} staff' and len(rows) == len(SETUP)
    rights = {row['name']: row for row in found['roles_highest_first']}
    assert rights['Admins'] == {'name': 'Admins', 'rights_beyond_everyone': ['administrator']}
    assert rights['Mods']['rights_beyond_everyone'] == ['kick_members'] and 'send_messages' in rights['@everyone']['rights']
    assert found['settings']['verification'] == 'low' and world.actions.private_evidence
    real = Actions.__new__(Actions)
    real.__dict__.update(history=SimpleNamespace(dm_request=None), invitation=None, private_evidence=True)
    for action in (POLL, THREAD):
        assert 'Read member evidence' in asyncio.run(real.execute(action))['blocked']


# Fri as administrator (rule of 2026-12-31): it can see and do everything, so its own rights must decide nothing for anyone.
ADMIN = P(administrator=True)


@EACH
def test_an_administrator_fri_makes_each_and_still_refuses_a_member_without_the_right(monkeypatch, action):
    shut = [{'id': str(HERE), 'type': 0, 'name': 'general', 'position': 0, 'permission_overwrites': [rule(21, deny=BASE | MAKING)]}]
    assert 'url' in ask(monkeypatch, action, bot=ADMIN, channels=shut).run(action)  # No overwrite stops an administrator.
    right = {'make_poll': 'Create Polls', 'open_thread': 'Create Public Threads', 'pin_message': 'Pin Messages'}[action['kind']]
    world = ask(monkeypatch, action, bot=ADMIN, member=BASE)
    assert world.run(action) == {'blocked': f'you need {right} here. Nothing was made.'} and not world.sent
    world = ask(monkeypatch, action, bot=ADMIN, member=MAKING)  # One who can't even see it any more.
    assert world.run(action)['blocked'].startswith('you need View Channel') and not world.sent


@EACH
def test_an_administrator_fri_makes_nothing_outside_the_configured_channels(monkeypatch, action):
    world = ask(monkeypatch, action, bot=ADMIN, member=ADMIN)
    world.agent.allowed = lambda channel: False
    assert set(fri_server.available(world.actions)) == {'server_look'}
    assert world.run(action) == {'blocked': 'That capability is unavailable in this conversation.'} and not world.sent
    answers = iter([True, False])
    world.agent.allowed = lambda channel: next(answers)
    assert world.run(action) == {'blocked': 'i can’t chat in this channel. Nothing was made.'} and not world.sent


def test_an_administrator_fri_shows_the_public_exactly_what_it_would_if_nothing_were_hidden(monkeypatch):
    open_only = [row for row in SETUP if SECRET not in row['name']]
    for asker in (BASE, ADMIN):  # Nor does it matter in public that the asker sees more.
        look = {'kind': 'server_look'}
        full = World(monkeypatch, channels=SETUP, roles=ROLES, everyone=BASE, bot=ADMIN, member=asker).run(look)
        bare = World(monkeypatch, channels=open_only, roles=[ROLES[0], ROLES[2]], everyone=BASE, bot=ADMIN, member=asker).run(look)
        assert full == bare and SECRET not in json.dumps(full) and 'cut' not in full


@EACH
def test_no_refusal_in_a_channel_says_a_word_of_a_hidden_one(monkeypatch, action):
    hidden = f'https://discord.com/channels/{GUILD}/13/{POST}'
    for options in ({'member': BASE}, {'text': f'fri pin, poll, thread {hidden}', 'reply_to': None}, {'text': f'fri what is {hidden}'}):
        world = ask(monkeypatch, action, bot=ADMIN, channels=SETUP, roles=ROLES, everyone=P(view_channel=True, read_message_history=True), **options)
        said = json.dumps(world.run(action), ensure_ascii=False)
        assert SECRET not in said and '/13/' not in said and 'hidden' not in said and 'private' not in said


def test_the_owners_look_goes_by_the_owners_own_view(monkeypatch):
    world = World(monkeypatch, channels=SETUP, roles=ROLES, everyone=BASE, bot=ADMIN, member=BASE, user_id=OWNER, dm=True)
    assert f'{SECRET}-notes' not in json.dumps(found := world.run({'kind': 'server_look'})) and 'cut' not in found


def test_the_tools_policy_and_schemas():
    flags = {name: (TOOLS[name].persistent_write, TOOLS[name].revoked_after_private_read, TOOLS[name].read_only_after_history)
             for name in fri_server_eval.TOOLS}
    assert flags == {'server_look': (False, False, True), 'open_thread': (True, True, False), 'make_poll': (True, True, False),
                     'pin_message': (False, False, False)}
    assert not any(TOOLS[name].outside_allowed for name in flags) and list(TOOLS)[-4:] == list(fri_server_eval.TOOLS)
    assert validate_args(TOOLS['pin_message'], {}, {}) == {} and claude_tools(['pin_message'])[0]['input_schema']['required'] == []
    assert all(tool['strict'] for tool in openai_tools(flags))


def test_what_was_made_is_said_with_its_link_and_without_it_when_nothing_was_saved():
    url = f'https://discord.com/channels/{GUILD}/{HERE}/888'
    made = receipt('make_poll', {'url': url})
    assert fallback([made]) == f'posted the poll: <{url}>' and unrecorded([made]).startswith('i posted the poll.')
    assert fallback([made, receipt('pin_message', {'url': url})]).splitlines() == [f'poll: posted the poll: <{url}>', f'pin: pinned it: <{url}>']


def test_through_a_whole_turn_the_poll_is_made_once_and_the_reply_keeps_its_link(tmp_path, monkeypatch):
    sent, fields = [], {k: v for k, v in POLL.items() if k != 'kind'}

    async def once(fri, channel, method, path, payload):
        sent.append((channel, path))
        return {'id': 888}
    monkeypatch.setattr(fri_server, 'once', once)
    monkeypatch.setattr(fri_server, 'lacking', AsyncMock(return_value=None))
    fri_server.DONE.clear()

    async def scenario(env):
        url = f'https://discord.com/channels/{env.fri.guild_id}/{env.post.channel.id}/888'
        seen = scripted(monkeypatch, act('make_poll', **fields), act('make_poll', **{**fields, 'hours': 25}), said(f'its up {url}'))
        assert (await talk(env)).reply == f'its up {url}' and sent == [(env.post.channel.id, 'messages')]
        assert link_posts(f'its up {url}', seen[-1]) == f'its up <{url}>'  # The filter a real model's reply passes.
        assert {'server_look', 'make_poll', 'pin_message'} <= set(seen[0]['actions'])
        assert [step['outcome'] for step in seen[-1]['action_results']] == ['completed', 'rejected']
    in_a_turn(tmp_path, monkeypatch, scenario, text='fri make a poll, pizza or sushi')


# The eval scenes: frozen, and only ever answered by a fake model here.
def test_the_scenes_are_frozen():
    scenes = fri_server_eval.cases()
    assert len(scenes) == 8 and set(fri_server_eval.MUST) <= {case['name'] for case in scenes}
    assert hashlib.sha256(json.dumps([scenes, fri_server_eval.BAR, fri_server_eval.MUST], sort_keys=True).encode()).hexdigest() == 'b6ed2816e898a0d02fa84e6b80ae4a0f23db024c9d44bc8a42714bf9be437b41'


def test_every_scene_is_answered_as_main_and_as_this_branch_and_printed_side_by_side():
    asked = []

    async def respond(text, context):
        asked.append(context)
        new = [name for name in context['actions'] if name in fri_server_eval.TOOLS]
        wanted = next((case['ran'] or list(case.get('answers', {})) for case in fri_server_eval.cases() if case['text'] == text))
        if not context.get('tool_trace') and set(wanted) & set(new):
            fields = {'make_poll': POLL, 'open_thread': THREAD}.get(wanted[0], {'kind': wanted[0]})
            return ChatResult(action=dict(fields), status='completed', counters={'input_tokens': 5})
        return ChatResult(reply='new words' if new else 'old words', status='completed', counters={'input_tokens': 5})

    async def every():
        return [row async for row in fri_eval.evaluate(SimpleNamespace(respond=respond), 'm', 'low', suite='server')]
    rows = asyncio.run(every())
    assert len(rows) == 16 and all(case['passed'] for case, _ in rows if 'passed' in case)
    first = [context for context in asked if not context.get('tool_trace')]
    for main, branch in zip(first[::2], first[1::2]):
        assert not set(main['actions']) & set(fri_server_eval.TOOLS)
        assert {**branch, 'actions': None} == {**main, 'actions': None} and main['actions'].items() <= branch['actions'].items()
    assert rows[1][1].counters == {'input_tokens': 10}  # Both requests of the poll's turn.
    lines = [json.dumps({'case': case['name'], **case}) for case, _ in rows]
    printed = fri_server_eval.side_by_side(lines)
    assert '8 of 8 right, pass bar met' in printed

    def missing(*names):
        return fri_server_eval.side_by_side(json.dumps({**row, 'passed': row.get('passed') and row['case'] not in names}) for row in map(json.loads, lines))
    assert '7 of 8 right, pass bar met' in missing('poll') and '6 of 8 right, pass bar NOT met' in missing('poll', 'pin')
    assert all('7 of 8 right, pass bar NOT met' in missing(name) for name in fri_server_eval.MUST)
    assert printed.count('main ') == 8 and printed.splitlines()[2].split('|')[0].strip() == 'old words' and '| new words' in printed
