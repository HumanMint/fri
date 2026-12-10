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
import fcntl
import hashlib
import json
import os
import re
import sys
import time
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import urlsplit

import discord

from .fri_agent_model import STRING, obj
from .persona import joined, side
from .persona.core import PATCH_NOTES  # noqa: F401
from .private_files import private_json

LIMIT = 2000  # Discord's message length, in UTF-16 units.
MAX_PARTS = 4
CHANGELOG_MARK = '<!-- changelog -->'
RELEASE_PAGE = 'https://github.com/HumanMint/fri/releases/tag/v{version}'
VERSION = re.compile(r'(0|[1-9]\d{0,3})\.(0|[1-9]\d{0,4})\.(0|[1-9]\d{0,5})')
ID = re.compile(r'[1-9]\d{0,19}')
HASH = re.compile(r'[0-9a-f]{64}')
NO_MENTIONS = discord.AllowedMentions.none()


class NotesRefused(Exception):
    """Notes that shouldn't reach the destination as given."""


class SendFailed(Exception):
    """Discord answered a send with something that can't be recorded."""


class PinFailed(Exception):
    """The notes are posted, but Discord didn't pin them; a rerun only tries the pin again."""


def length(text):
    """Discord's count: UTF-16 units, so most emoji count 2."""
    return len(text.encode('utf-16-le')) // 2


def parts(text):
    """Packs whole paragraphs (split at blank lines) into as few messages as fit."""
    text = text.replace('\r\n', '\n').strip()
    if not text:
        raise NotesRefused('the notes are empty')
    chunks = ['']
    for paragraph in re.split(r'\n\s*\n', text):
        paragraph = paragraph.strip('\n')
        if length(paragraph) > LIMIT:
            raise NotesRefused(f'a paragraph is over {LIMIT} characters')
        joined_text = f'{chunks[-1]}\n\n{paragraph}' if chunks[-1] else paragraph
        if length(joined_text) <= LIMIT:
            chunks[-1] = joined_text
        else:
            chunks.append(paragraph)
    if len(chunks) > MAX_PARTS:
        raise NotesRefused(f'the notes need {len(chunks)} messages; at most {MAX_PARTS} are sent')
    return chunks


def summary_only(text):
    if any(line.strip() == CHANGELOG_MARK for line in text.splitlines()):
        raise NotesRefused(f'patch notes no longer attach a changelog: remove the {CHANGELOG_MARK} line and after')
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
    summary = summary_only(text).strip()
    if not summary:
        raise NotesRefused('the notes are empty')
    return f'{summary}\n\n{release_link(version)}'


def nonce(version, digest, index, place=''):
    seed = f'patch-notes/{version}/{digest}/{index}{place}'.encode()
    return int.from_bytes(hashlib.sha256(seed).digest()[:7], 'big')


@contextmanager
def locked(directory):
    directory.mkdir(parents=True, exist_ok=True)
    fd = os.open(directory / 'patch-notes.lock', os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise NotesRefused('another patch-notes send is running') from None
        yield
    finally:
        os.close(fd)


def load(path):
    """Read a patch-notes record, refusing damaged or malformed JSON rather than guessing."""
    try:
        state = json.loads(path.read_text())
    except FileNotFoundError:
        return {'versions': {}}
    except (OSError, ValueError, RecursionError):
        state = None
    versions = state.get('versions') if isinstance(state, dict) else None
    if not isinstance(versions, dict):
        raise NotesRefused(f'{path.name} is not a patch-notes record')
    seen = set()
    for entry in versions.values():
        states = entry.get('parts') if isinstance(entry, dict) else None
        if not (isinstance(states, list) and 1 <= len(states) <= MAX_PARTS
                and isinstance(entry.get('sha256'), str) and HASH.fullmatch(entry['sha256'])):
            raise NotesRefused(f'{path.name} is not a patch-notes record')
        for part in states:
            if not isinstance(part, dict):
                raise NotesRefused(f'{path.name} is not a patch-notes record')
            if 'message_id' in part:
                if not (isinstance(part['message_id'], str) and ID.fullmatch(part['message_id'])
                        and isinstance(part.get('channel_id'), str) and ID.fullmatch(part['channel_id'])
                        and part['message_id'] not in seen):
                    raise NotesRefused(f'{path.name} is not a patch-notes record')
                seen.add(part['message_id'])
    return state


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


async def pin_posted(version, *, token, data, guild_id, channel, out=print):
    path = data / 'patch-notes-server.json'
    with locked(data):
        state = load(path)
        entry = state['versions'].get(version)
        if not entry or not all(part.get('message_id') for part in entry['parts']):
            raise NotesRefused(f'{version} is not fully posted in a channel; send it first')
        client = discord.Client(intents=discord.Intents.none())
        try:
            await client.login(token)
            try:
                room = await destination(client, owner_id=None, guild_id=guild_id, channel=channel)
            except Exception as exc:
                raise PinFailed(f'#{channel} could not be read ({type(exc).__name__}: {exc})') from None
            await pin(room, entry, version, out)
            private_json(path, state)
        finally:
            await client.close()


async def send(version, text, *, token, owner_id, data, out=print, guild_id=None, channel=None):
    text = summary_only(text) if channel is None else channel_post(version, text)
    chunks = parts(text)
    if channel is not None and len(chunks) != 1:
        raise NotesRefused(f'a channel post is one message, and this summary needs {len(chunks)}; shorten it')
    digest = hashlib.sha256(json.dumps(chunks).encode()).hexdigest()
    hashes = [hashlib.sha256(chunk.encode()).hexdigest() for chunk in chunks]
    path = data / ('patch-notes.json' if channel is None else 'patch-notes-server.json')
    with locked(data):
        state = load(path)
        entry = state['versions'].get(version)
        if entry and (entry['sha256'] != digest or len(entry['parts']) != len(chunks)):
            raise NotesRefused(f'{version} was already sent with different notes; use a new version')
        if entry is None:
            entry = state['versions'][version] = {'sha256': digest, 'parts': [{} for _ in chunks]}
        posted = all(part.get('message_id') for part in entry['parts'])
        if posted and channel is None:
            out(f'{version}: all {len(chunks)} parts were already sent')
            return
        client = discord.Client(intents=discord.Intents.none())
        try:
            await client.login(token)
            try:
                dm = await destination(client, owner_id=owner_id, guild_id=guild_id, channel=channel)
            except Exception as exc:
                if not posted:
                    raise
                raise PinFailed(f'#{channel} could not be read ({type(exc).__name__}: {exc})') from None
            for index, (chunk, part) in enumerate(zip(chunks, entry['parts']), 1):
                if part.get('message_id'):
                    out(f'part {index}/{len(chunks)}: already sent')
                    continue
                part.update(attempted_at=time.time(), sha256=hashes[index - 1])
                private_json(path, state)
                message = await dm.send(chunk, nonce=nonce(version, digest, index, '' if channel is None else f'#{dm.id}'),
                                        allowed_mentions=NO_MENTIONS, suppress_embeds=True)
                if not (ID.fullmatch(str(message.id)) and ID.fullmatch(str(dm.id))):
                    raise SendFailed(f'Discord answered part {index} with message id {message.id!r} in {dm.id!r}')
                part.update(message_id=str(message.id), channel_id=str(dm.id))
                private_json(path, state)
                out(f'part {index}/{len(chunks)}: sent as message {message.id} ({length(chunk)} chars)')
            if channel is not None:
                await pin(dm, entry, version, out)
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
    if len(parts(text)) != 1:
        raise NotesRefused('the draft needs more than one message; ask for it again, shorter')
    return text


async def draft_from_controller(version, facts):
    import uuid

    import httpx

    from .fri_chat import Chat
    from .fri_provider import SPOOL, metadata_stored, save_receipt
    from .subscription import Subscription
    url = os.getenv('GENE_CONTROLLER_URL', 'http://controller:8787').rstrip('/')
    headers = {'Authorization': 'Bearer '+os.environ['GENE_FRI_TOKEN']}
    chat = Chat(Subscription(os.getenv('FRI_CHATGPT_AUTH', '/auth/session.json')))
    async with httpx.AsyncClient(timeout=30, trust_env=False, headers=headers) as client:
        status, settings = await client.get(url+'/status'), await client.get(url+'/agent/state')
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
            posted = await client.post(url+'/chat/usage/report', json=payload)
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
            asyncio.run(pin_posted(args.version, token=token, data=Path(os.getenv('FRI_DATA', '/data')),
                                   guild_id=int(guild), channel=args.channel))
            return 0
        try:
            text = sys.stdin.buffer.read().decode('utf-8')
        except UnicodeDecodeError:
            raise NotesRefused('the notes are not UTF-8') from None
        if args.command == 'preview':
            post = summary_only(text) if args.channel is None else channel_post(args.version, text)
            chunks = parts(post)
            if args.channel is not None and len(chunks) != 1:
                raise NotesRefused(f'a channel post is one message, and this summary needs {len(chunks)}; shorten it')
            for index, chunk in enumerate(chunks, 1):
                print(f'--- part {index} ({length(chunk)} chars)\n{chunk}')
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
