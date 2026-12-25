"""Release patch notes, drafted by Fri and sent from the maintainer side after a release.

    docker exec -i fri-runtime-1 python -m fri.fri_patch_notes draft 0.7.0 < facts.md > notes.md
    python -m fri.fri_patch_notes preview 0.7.0 --channel fri-chat < notes.md
    docker exec -i fri-runtime-1 python -m fri.fri_patch_notes send 0.7.0 --channel fri-chat < notes.md
    docker exec -i fri-runtime-1 python -m fri.fri_patch_notes pin 0.7.0 --channel fri-chat
    docker exec -i fri-runtime-1 python -m fri.fri_patch_notes send 0.7.0 < note.md

Exit codes: 0 sent (or already sent) and, in a channel, pinned; 2 refused; 1 Discord or network failed;
3 posted but not pinned."""

import argparse
import asyncio
import hashlib
import json
import os
import re
import sys
from pathlib import Path
from urllib.parse import urlsplit

import discord

from .fri_agent_model import STRING, obj
from .fri_memory import units
from .persona import joined, side
from .private_files import private_json

LIMIT = 2000  # Discord's message length, in UTF-16 units.
RELEASE_PAGE = 'https://github.com/HumanMint/fri/releases/tag/v{version}'
VERSION = re.compile(r'(0|[1-9]\d{0,3})\.(0|[1-9]\d{0,4})\.(0|[1-9]\d{0,5})')
ID = re.compile(r'[1-9]\d{0,19}')
NO_MENTIONS = discord.AllowedMentions.none()


class NotesRefused(Exception):
    """Notes that shouldn't reach the destination as given."""


class SendFailed(Exception):
    """Discord answered a send with something that can't be recorded."""


class PinFailed(Exception):
    """The notes are posted, but Discord didn't pin them; a rerun only tries the pin again."""


def one_message(text):
    """The notes as the one message they go out as."""
    text = text.replace('\r\n', '\n').strip()
    if not text:
        raise NotesRefused('the notes are empty')
    if units(text) > LIMIT:
        raise NotesRefused(f'the notes are {units(text)} characters; one message holds {LIMIT}, so shorten them')
    return text


def release_link(version):
    url = (os.getenv('FRI_RELEASE_NOTES_URL') or RELEASE_PAGE).replace('{version}', version)
    parsed = urlsplit(url) if re.fullmatch(r'[^\s()<>]+', url) else None
    try:
        host = parsed.hostname if parsed and parsed.port != 0 else None
    except ValueError:
        host = None
    if not (parsed and parsed.scheme == 'https' and host and re.fullmatch(r'[a-z0-9-]+(\.[a-z0-9-]+)+', host)):
        raise NotesRefused('FRI_RELEASE_NOTES_URL must be an https URL with a host name, and no spaces or brackets')
    return f'for more detailed patch notes: [click here]({url})'


def channel_post(version, text):
    summary = text.strip()
    if not summary:
        raise NotesRefused('the notes are empty')
    return f'{summary}\n\n{release_link(version)}'


def nonce(version, digest, place=''):
    seed = f'patch-notes/{version}/{digest}/1{place}'.encode()
    return int.from_bytes(hashlib.sha256(seed).digest()[:7], 'big')


def load(path):
    """A patch-notes record. `parts` holds one message, or several for notes sent before they had to fit one."""
    try:
        return json.loads(path.read_text())
    except FileNotFoundError:
        return {'versions': {}}


async def destination(client, *, owner_id, guild_id, channel):
    if channel is None:
        owner = await client.fetch_user(owner_id)
        return await owner.create_dm()
    from .guild_channels import guild_channels
    guild = await client.fetch_guild(guild_id)
    found = [c for c in await guild_channels(guild) if c.type == discord.ChannelType.text and c.name == channel]
    if len(found) != 1:
        raise NotesRefused(f'the server has {len(found)} text channels named #{channel}; need exactly one')
    return found[0]


async def pin(room, entry, version, out):
    message_id, channel_id = entry['parts'][0]['message_id'], entry['parts'][0]['channel_id']
    where = f'#{getattr(room, "name", room.id)}'
    if str(room.id) != channel_id:
        raise PinFailed(f'{version} was posted in channel {channel_id}, not {where} ({room.id}); nothing was pinned')
    try:
        message = await room.fetch_message(int(message_id))
        if not message.pinned:
            try:
                await message.pin(reason=f'Fri patch notes {version}')
            except discord.HTTPException:
                if not (await room.fetch_message(int(message_id))).pinned:
                    raise
    except discord.NotFound:
        raise PinFailed(f'message {message_id} is no longer in {where}; it was not posted again') from None
    except discord.Forbidden as exc:
        raise PinFailed(f'Fri may not pin in {where}; it needs Pin Messages and Read Message History ({exc})') from None
    except discord.HTTPException as exc:
        if exc.code == 30003:
            raise PinFailed(f'{where} has Discord\'s maximum of 250 pins; none was removed to make room') from None
        raise PinFailed(f'Discord failed the pin ({exc})') from None
    except Exception as exc:
        raise PinFailed(f'{type(exc).__name__}: {exc}') from None
    entry['pinned'] = message_id
    out(f'{version}: message {message_id} is pinned in {where}')


async def send(version, text, *, token, owner_id, data, out=print, guild_id=None, channel=None):
    """Send the notes once, and pin them in a channel. No text: only pin what the record says was posted there."""
    path = data / ('patch-notes.json' if channel is None else 'patch-notes-server.json')
    state = load(path)
    entry = state['versions'].get(version)
    if text is None:
        if not entry or not all(part.get('message_id') for part in entry['parts']):
            raise NotesRefused(f'{version} is not fully posted in a channel; send it first')
    else:
        text = one_message(text if channel is None else channel_post(version, text))
        digest = hashlib.sha256(json.dumps([text]).encode()).hexdigest()
        if entry and entry['sha256'] != digest:
            raise NotesRefused(f'{version} was already sent with different notes; use a new version')
        entry = state['versions'].setdefault(version, {'sha256': digest, 'parts': [{}]})
    posted = all(part.get('message_id') for part in entry['parts'])
    if posted and channel is None:
        out(f'{version}: already sent')
        return
    client = discord.Client(intents=discord.Intents.none())
    try:
        await client.login(token)
        try:
            room = await destination(client, owner_id=owner_id, guild_id=guild_id, channel=channel)
        except Exception as exc:
            if not posted:
                raise
            raise PinFailed(f'#{channel} could not be read ({type(exc).__name__}: {exc})') from None
        if not posted:
            private_json(path, state)
            message = await room.send(text, nonce=nonce(version, digest, '' if channel is None else f'#{room.id}'),
                                      allowed_mentions=NO_MENTIONS, suppress_embeds=True)
            if not (ID.fullmatch(str(message.id)) and ID.fullmatch(str(room.id))):
                raise SendFailed(f'Discord answered with message id {message.id!r} in {room.id!r}')
            entry['parts'][0].update(message_id=str(message.id), channel_id=str(room.id))
            private_json(path, state)
            out(f'{version}: sent as message {message.id} ({units(text)} chars)')
        if channel is not None:
            await pin(room, entry, version, out)
            private_json(path, state)
    finally:
        await client.close()


DRAFT = obj({'notes': STRING})


async def draft(version, facts, *, chat, model, effort, voice_notes='', **routing):
    from .fri_agent_model import analyze
    instruction = joined(side('patch_notes', {'voice_notes': voice_notes}))
    result, counters, status = await analyze(chat, instruction, {'version': version, 'facts': facts},
                                             model, effort, DRAFT, **routing)
    return (result.get('notes') or '').strip(), counters, status


def drafted(text, status):
    if status != 'completed' or not text:
        raise SendFailed(f'the draft came back {status}')
    return one_message(text)


async def draft_from_controller(version, facts):
    import uuid

    from .fri_chat import Chat
    from .fri_provider import SPOOL, metadata_stored, save_receipt
    from .state.embed import local_client
    from .subscription import Subscription
    headers = {'Authorization': 'Bearer '+os.environ['GENE_FRI_TOKEN']}
    chat = Chat(Subscription(os.getenv('FRI_CHATGPT_AUTH', '/auth/session.json')))
    async with local_client(headers, default_url='http://controller:8787') as client:
        status, settings = await client.get('/status'), await client.get('/agent/state')
        status.raise_for_status()
        settings.raise_for_status()
        status, config = status.json(), settings.json()['config']
        usage = Path(os.getenv('FRI_DATA', '/data'))/'usage'
        receipts = []

        def record(provider, model, effort, attempt, failover):
            report = {'attempt_id': uuid.uuid4().hex, 'model': model, 'effort': effort,
                      'status': attempt.status, 'counters': attempt.counters, 'role': 'evaluation'}
            payload = save_receipt(usage, report, provider, attempt.cost_micros, failover)
            receipts.append((report, payload))

        routing = {'provider_config': status, 'record': record} if 'provider' in status else {}
        text, counters, done = await draft(version, facts, chat=chat, model=status['chat_model'],
                                           effort=status['chat_effort'], voice_notes=config.get('voice_notes') or '',
                                           **routing)
        if not receipts:
            from .fri_agent_model import Analysis
            record('chatgpt', status['chat_model'], status['chat_effort'], Analysis({}, counters, done), None)
        for report, payload in receipts:
            posted = await client.post('/chat/usage/report', json=payload)
            posted.raise_for_status()
            name = report['attempt_id']+'.json'
            (usage/name).unlink(missing_ok=True)
            if payload is not report and metadata_stored(posted.json()):
                (usage/SPOOL/name).unlink(missing_ok=True)
    return drafted(text, done)


def main(argv=None):
    parser = argparse.ArgumentParser(prog='python -m fri.fri_patch_notes',
                                     description='Draft, preview or send one release\'s patch notes, read from stdin.')
    parser.add_argument('command', choices=('draft', 'send', 'preview', 'pin'))
    parser.add_argument('version', help='the release version, like 0.4.0')
    parser.add_argument('--channel', help='post in this text channel of the server (like fri-chat) instead of DM')
    args = parser.parse_args(argv)
    if not VERSION.fullmatch(args.version):
        parser.error('version must look like 0.4.0')
    if args.channel is not None and (args.command not in ('send', 'pin', 'preview') or
                                     not re.fullmatch(r'[a-z0-9_-]{1,100}', args.channel)):
        parser.error('--channel takes a channel name like fri-chat, with send, pin or preview')
    if args.command == 'pin' and args.channel is None:
        parser.error('pin takes --channel: only channel posts are pinned')
    try:
        if args.command == 'pin':
            token, guild = os.getenv('DISCORD_TOKEN', ''), os.getenv('GENE_GUILD_ID', '')
            if not token or not ID.fullmatch(guild):
                raise NotesRefused('DISCORD_TOKEN and GENE_GUILD_ID must be set')
            asyncio.run(send(args.version, None, token=token, owner_id=None, data=Path(os.getenv('FRI_DATA', '/data')),
                             guild_id=int(guild), channel=args.channel))
            return 0
        try:
            text = sys.stdin.buffer.read().decode('utf-8')
        except UnicodeDecodeError:
            raise NotesRefused('the notes are not UTF-8') from None
        if args.command == 'preview':
            post = one_message(text if args.channel is None else channel_post(args.version, text))
            print(f'--- {units(post)} chars\n{post}')
            return 0
        if args.command == 'draft':
            if not text.strip():
                raise NotesRefused('the facts are empty')
            print(asyncio.run(draft_from_controller(args.version, text)))
            return 0
        token, owner, guild = os.getenv('DISCORD_TOKEN', ''), os.getenv('GENE_OWNER_ID', ''), os.getenv('GENE_GUILD_ID', '')
        if not token or not ID.fullmatch(owner):
            raise NotesRefused('DISCORD_TOKEN and GENE_OWNER_ID must be set')
        if args.channel is not None and not ID.fullmatch(guild):
            raise NotesRefused('GENE_GUILD_ID must be set to post in a channel')
        asyncio.run(send(args.version, text, token=token, owner_id=int(owner), data=Path(os.getenv('FRI_DATA', '/data')),
                         guild_id=int(guild) if args.channel is not None else None, channel=args.channel))
    except NotesRefused as exc:
        print(f'refused: {exc}', file=sys.stderr)
        return 2
    except PinFailed as exc:
        print(f'posted, not pinned: {exc}', file=sys.stderr)
        return 3
    except Exception as exc:
        print(f'failed: {type(exc).__name__}: {exc}', file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main())
