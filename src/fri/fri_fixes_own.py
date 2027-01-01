"""Fri's own errors, counted by type, file and function alone: never a message, an argument or a value. In memory, so a
restart starts at zero. Three of one kind in a day file one job about Fri's own code (see state.repair_store.own)."""

import json
import time
import traceback
from pathlib import Path

import aiohttp
import discord
import httpx

from .feedback import UserFeedbackCheckFailure
from .private_files import private_json

ROOT, DAY, ENOUGH = Path(__file__).parent, 86400, 3
SEEN, SETTLED = {}, set()
# Someone else's trouble: the controller away or refusing, Discord, the network, a timeout.
OUTSIDE = (UserFeedbackCheckFailure, discord.DiscordException, httpx.HTTPError, aiohttp.ClientError, ConnectionError, TimeoutError)


def note(exc, kind=None):
    if kind is None and isinstance(exc, OUTSIDE):
        return
    where = 'fri_chat.py', 'invalid'  # A reply refused without raising.
    for frame, _ in traceback.walk_tb(exc.__traceback__):
        path = Path(frame.f_code.co_filename)
        if path.is_relative_to(ROOT):
            where = path.relative_to(ROOT).as_posix(), frame.f_code.co_name
    SEEN.setdefault((kind or type(exc).__name__, *where), []).append(time.time())


def counted():
    for key, times in SEEN.items():
        SEEN[key] = [at for at in times if at > time.time()-DAY]
    return [dict(zip(('type', 'file', 'function'), key), count=len(times)) for key, times in SEEN.items() if times]


async def check(agent):
    """Heartbeat stage. One refused for now (coding off, two tries today) is asked again on the next pass."""
    for fault in counted():
        key = ' '.join((fault['type'], fault['file'], fault['function']))
        if fault['count'] >= ENOUGH and key not in SETTLED:
            answer = await agent.fri.api('POST', '/repairs/own', {'user_id': str(agent.fri.user.id), **fault})
            if answer.get('closed'):
                await tell(agent.fri, f"{answer['live']} {key}", fault)
            if answer.get('closed') or answer['accepted']:
                SETTLED.add(key)


async def tell(fri, key, fault):
    """The owner, once per fault and live version, also after a restart."""
    path = fri.data/'own-faults.json'
    told = json.loads(path.read_text()) if path.exists() else []
    if key not in told:
        owner = fri.get_user(fri.owner_id) or await fri.fetch_user(fri.owner_id)
        await owner.send(discord.utils.escape_markdown('i found something broken in me that i may not fix: '
            f"{fault['type']} in {fault['file']}. a maintainer has to."), allowed_mentions=discord.AllowedMentions.none())
        private_json(path, [*told, key][-200:])
