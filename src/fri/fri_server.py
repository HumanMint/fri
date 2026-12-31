"""Looking at the server's setup, and what Fri makes in the channel it was asked in: a thread, a poll or a pin.

Facts and rights are read from Discord at the call, never from the cache or the model. A message gets one of the three,
sent once. No roles, permissions, deletions, unpins or private threads."""

import asyncio
import json
import re
from collections import deque
from itertools import accumulate

import discord
import httpx

from .fri_memory import units
from .fri_scope import PUBLIC_THREADS, server_wide, with_roles
from .fri_workspace import CHANGED, in_owner_dm, taken_back
from .guild_channels import guild_channels
from .privacy import clean

SITE, NOTHING = 'https://discord.com/channels', ' Nothing was made.'
UNSURE = {'uncertain': 'Discord did not confirm it. Look in the channel first.'}
ASKED = {'open_thread': r'(?i)\bthreads?\b', 'make_poll': r'(?i)\b(poll|vote|survey)s?\b', 'pin_message': r'(?i)\bpin\b'}
NEEDS = {'open_thread': ['create_public_threads'], 'make_poll': ['send_messages', 'create_polls'], 'pin_message': ['pin_messages']}
QUOTED = re.compile(r'^\s*>>>.*|^\s*>[^\n]*|```.*?```|`[^`\n]*`', re.M | re.S)  # Someone else's words, or an example.
DONE = deque(maxlen=500)  # Messages that already had their one try, so one heard again makes nothing more.


def available(actions):
    channel = getattr(actions.event, 'channel', None)
    if (not isinstance(actions.event, discord.Message) or actions.guild != actions.fri.guild_id or getattr(actions, 'ambient', False)
            or getattr(getattr(actions, 'invitation', None), 'outside', False)):
        return {}
    if (not actions.public or not actions.agent.allowed(channel)
            or isinstance(channel, discord.Thread) and channel.type not in PUBLIC_THREADS):
        return {'server_look': {}}
    return {'server_look': {}, 'make_poll': {}, 'pin_message': {}, **({'open_thread': {}} if isinstance(channel, discord.TextChannel) else {})}


async def execute(actions, action):
    if action['kind'] not in available(actions):
        return {'blocked': 'That capability is unavailable in this conversation.'}
    try:
        return await (look(actions) if action['kind'] == 'server_look' else make(actions, action))
    except discord.HTTPException:  # Only reads go through discord.py here, so nothing was sent.
        return {'error': 'Discord did not answer a check.' + NOTHING}


def fit(rows, room):
    """The first rows that fit in `room` characters, and how many are left out."""
    kept = sum(size <= room for size in accumulate(len(json.dumps(row, ensure_ascii=False)) for row in rows))
    return rows[:kept], len(rows)-kept


def seen_by(channel, roles):
    """Everyone, everyone but some, or only some: roles by name, single members as mentions."""
    everyone = channel.permissions_for(channel.guild.default_role).view_channel
    odd = [clean(role.name, 60) for role in roles if channel.permissions_for(role).view_channel != everyone]
    odd += [f'<@{target.id}>' for target, rule in channel.overwrites.items()
            if not isinstance(target, discord.Role) and rule.view_channel is (not everyone)]
    names = odd[:12] + [f'and {len(odd)-12} more']*(len(odd) > 12)
    return {'everyone_except': names} if everyone and names else 'everyone' if everyone else {'only': names}


async def look(actions):
    """The setup as Discord has it now. Outside the owner's DM, what isn't open to everyone is left out unsaid."""
    fri, owner = actions.fri, in_owner_dm(actions)
    actions.private_evidence |= owner  # Before any wait: nothing from it can go into a thread, poll, post or note.
    fresh, listed = await fri.fetch_guild(fri.guild_id, with_counts=False), await guild_channels(fri.get_guild(fri.guild_id))
    roles, base = sorted(fresh.roles, reverse=True), {name for name, on in fresh.default_role.permissions if on}
    channels = [with_roles(c, roles) for c in listed if isinstance(c, discord.abc.GuildChannel)]
    me = await fri.get_guild(fri.guild_id).fetch_member(actions.user)  # Fri may be an administrator: its own view proves nothing.
    channels = [c for c in channels if (c.permissions_for(me).view_channel if owner else server_wide(c, c))]
    if not owner:
        roles = [r for r in roles if not r.is_default() and (r.hoist or r.mentionable)]  # What Discord shows every member.
    groups = {c.id: c for c in channels if isinstance(c, discord.CategoryChannel)}

    def place(c):
        group = groups.get(c.category_id) or groups.get(c.id)
        return (group.position, group.id, c is not group, c.position) if group else (-1, 0, True, c.position)

    def channel(c):
        row = {'name': clean(c.name, 80), 'type': str(c.type)}
        if c.category_id in groups:
            row['category'] = clean(groups[c.category_id].name, 80)
        if owner:
            row.update(seen_by=seen_by(c, roles), everyone_can_post=c.permissions_for(c.guild.default_role).send_messages,
                       slowmode_seconds=getattr(c, 'slowmode_delay', 0), age_restricted=c.is_nsfw())
        return row

    def role(r):
        held = {name for name, on in r.permissions if on}
        rights = {'administrator'} if 'administrator' in held else held if r.is_default() else held-base
        return {'name': clean(r.name, 60), 'rights' if r.is_default() else 'rights_beyond_everyone': sorted(rights)}
    rows, less = fit([channel(c) for c in sorted(channels, key=place)], 9000)
    named, fewer = fit([role(r) if owner else clean(r.name, 60) for r in roles], 4000)
    result = {'kind': 'server_look', 'channels': rows, 'roles_highest_first': named,
              'covers': 'every channel the owner can see, for the owner only' if owner else 'only what everyone in the server can see'}
    if owner:
        less += sum(not isinstance(c, discord.abc.GuildChannel) for c in listed)  # Of a type discord.py can't read.
        result['settings'] = {'verification': str(fresh.verification_level), 'media_filter': str(fresh.explicit_content_filter),
                              'default_notifications': fresh.default_notifications.name, 'moderators_need_2fa': bool(fresh.mfa_level)}
    return {**result, 'cut': f'Not shown: {less} more channels, {fewer} more roles.'} if less or fewer else result


async def lacking(actions, needs):
    """Why it can't be made here now, by what Discord says of the channel, the member and Fri; None if it can."""
    fri, guild = actions.fri, actions.fri.get_guild(actions.fri.guild_id)
    channel = await fri.fetch_channel(actions.event.channel.id)
    parent = await fri.fetch_channel(channel.parent_id) if isinstance(channel, discord.Thread) else channel
    parent = with_roles(parent, await guild.fetch_roles())
    needs = [need+'_in_threads'*(need == 'send_messages' and isinstance(channel, discord.Thread)) for need in needs]+['manage_threads']*getattr(channel, 'locked', False)
    for who, user in (('you', actions.user), ('i', fri.user.id)):
        rights = parent.permissions_for(await guild.fetch_member(user))
        if missing := [need.replace('_', ' ').title().replace(' In ', ' in ') for need in needs if not getattr(rights, need)]:
            return f"{who} need {' and '.join(missing)} here."
    return None if fri.agent.config['enabled'] and fri.agent.allowed(channel) else 'i can’t chat in this channel.'


def plain(value, most, what):
    """One line of text within Discord's limit, or a ValueError saying what is wrong with it."""
    value = ' '.join(value.split())
    if not value or units(value) > most or clean(value, most) != value:
        raise ValueError(f'{what} needs 1 to {most} characters, without secrets.')
    return value


def written(action):
    """What Discord is sent of the model's words, checked against Discord's limits."""
    if action['kind'] != 'make_poll':
        return {'name': plain(action['title'], 100, 'A thread title')} if action['kind'] == 'open_thread' else None
    answers = [plain(line, 55, 'Each answer') for line in action['answers'].splitlines() if line.strip()]
    if not 2 <= len({answer.casefold() for answer in answers}) == len(answers) <= 10 or not 1 <= action['hours'] <= 32*24:
        raise ValueError('A poll needs 2 to 10 different answers and runs 1 to 768 hours (32 days).')
    return {'question': {'text': plain(action['question'], 300, 'A poll question')}, 'duration': action['hours'],
            'answers': [{'poll_media': {'text': answer}} for answer in answers], 'allow_multiselect': action['multiple']}


async def make(actions, action):
    kind, event, fri, said = action['kind'], actions.event, actions.fri, QUOTED.sub('', actions.message)
    here, target = event.channel.id, event.id
    if not re.search(ASKED[kind], said):
        return {'blocked': 'Their own current message has to ask for it.' + NOTHING}
    try:
        body, original = written(action), await event.channel.fetch_message(event.id)
    except ValueError as exc:
        return {'blocked': str(exc) + NOTHING}
    except discord.NotFound:
        return {'blocked': CHANGED}
    if (original.author.id != actions.user or original.webhook_id or original.content != event.content or
            (await fri.api('POST', '/chat/context', actions.scope))['revision'] != actions.revision):
        return {'blocked': CHANGED}
    if why := await lacking(actions, ['view_channel', 'read_message_history', *NEEDS[kind]]):
        return {'blocked': why + NOTHING}
    if kind == 'pin_message':  # The post they replied to, or one of this channel they linked: never one the model names.
        link = re.search(rf'discord(?:app)?\.com/channels/{fri.guild_id}/{here}/(\d{{1,20}})', said)
        target = original.reference.message_id if original.type is discord.MessageType.reply else int(link[1]) if link else None
        if target is None:
            return {'blocked': 'Reply to the message to pin, or paste its link.' + NOTHING}
        try:
            if (await event.channel.fetch_message(target)).pinned:
                return {'blocked': 'That message is already pinned.', 'url': f'{SITE}/{fri.guild_id}/{here}/{target}'}
        except discord.NotFound:
            return {'blocked': 'That message is gone.' + NOTHING}
        request = 'PUT', f'messages/pins/{target}', None
    elif kind == 'open_thread':  # On the request itself: Discord allows one thread per message.
        request = 'POST', f'messages/{target}/threads', body
    else:  # Replying to the request, so Discord refuses it if that's gone.
        request = 'POST', 'messages', {'poll': body, 'allowed_mentions': {'parse': []}, 'nonce': str(target), 'enforce_nonce': True,
                                       'message_reference': {'message_id': str(target), 'channel_id': str(here), 'fail_if_not_exists': True}}
    if event.id in DONE:
        return {'blocked': 'One thread, poll or pin per message, and this one had its try. Ask in a new message.'}
    if taken_back(actions):  # Last, after every wait.
        return {'blocked': CHANGED}
    DONE.append(event.id)
    made = await once(fri, here, *request)
    if 'id' not in made:
        return made
    place = made['id'] if kind == 'open_thread' else f"{here}/{made['id'] or target}"
    return {'kind': kind, 'url': f'{SITE}/{fri.guild_id}/{place}'}


async def once(fri, channel, method, path, payload):
    """One attempt outside discord.py's retrying client, as fri_workspace.send_once. A 4xx is Discord's refusal, so
    nothing was made; anything else but a readable success leaves it open."""
    try:
        async with asyncio.timeout(25), httpx.AsyncClient(timeout=20, trust_env=False, follow_redirects=False) as client:
            response = await client.request(method, f'https://discord.com/api/v10/channels/{channel}/{path}',
                                            headers={'Authorization': 'Bot '+fri.http.token}, json=payload)
        if response.is_client_error:
            return {'error': f"Discord refused it: {clean(str(response.json()['message']), 200)}." + NOTHING}
        return {'id': int(response.json()['id']) if payload else None} if response.is_success else UNSURE
    except (httpx.HTTPError, TimeoutError, ValueError, KeyError, TypeError):
        return UNSURE
