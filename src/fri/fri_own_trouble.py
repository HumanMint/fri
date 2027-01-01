"""What keeps failing in Fri itself: failed heartbeat stages and thrown-away replies, told to the owner in a DM. Counted in
memory by fixed reasons, types and places in Fri's code alone, never an error's text, an argument or a value."""

import json
import logging
import os
import time
import traceback
from pathlib import Path

import aiohttp
import discord
import httpx

from .feedback import UserFeedbackCheckFailure
from .private_files import private_json

LOG, ROOT = logging.getLogger(__name__), Path(__file__).parent
# First guesses: check them against a week of live counts.
GAP, DAY = 600, 86400  # A fault counts once per GAP, within a DAY. A failed DM is retried after GAP; one goes out a DAY.
ENOUGH, ENOUGH_SLIPS = 3, 6  # Told at this count; the second is for replies lost to the model's ordinary slips.
# Someone else's trouble: the controller away or refusing, Discord, the network, a timeout.
OUTSIDE = (UserFeedbackCheckFailure, discord.DiscordException, httpx.HTTPError, aiohttp.ClientError, ConnectionError, TimeoutError)
ACTIONS = ('Invalid or unavailable action', 'More than one tool call', 'Exactly one tool call at a time',
           'A tool call without its stop')
WHY = {  # Why a reply was thrown away, by ChatResult.detail; any other: it came in a form Fri can't send.
    **dict.fromkeys(ACTIONS, 'the model asked for an action in a way i couldn\'t use.'),
    'JSONDecodeError': 'the model\'s answer wasn\'t readable.',
    'This turn needs a text response or action': 'it had no words where words were needed.',
    'Invalid draft once its links are checked': 'the request in it didn\'t fit anymore once i had checked its links.'}
SEEN, TOLD = {}, {}  # When each fault was counted; what the owner was told, as in the file, and the last try.


def note(kind, reason, exc):
    """Count one fault: kind is the stage's name or 'reply', reason a fixed text or a type's name."""
    if isinstance(exc, OUTSIDE):
        return
    file, function = 'fri_chat.py', 'invalid'  # A reply refused without raising.
    for frame, _ in traceback.walk_tb(exc.__traceback__):
        path = Path(frame.f_code.co_filename)
        if path.is_relative_to(ROOT):
            file, function = path.relative_to(ROOT).as_posix(), frame.f_code.co_name
    now = time.time()
    times = [at for at in SEEN.get((kind, reason, file, function), []) if at > now-DAY]
    if not times or now-times[-1] >= GAP:
        times.append(now)
    SEEN[kind, reason, file, function] = times


def message(faults, version):
    told, small = [], []
    for (kind, reason, file, function), count in faults.items():
        what, why = f'one of my background checks broke at least {count} times today.', 'i can\'t tell from here.'
        if kind == 'reply':
            what = f'i had to throw away at least {count} replies today.'
            why = WHY.get(reason, 'the answer came in a form i can\'t send.')
        told.append(f'{what}\nwhy: {why}')
        name = reason if reason.isidentifier() else 'Refused'  # A fixed text is always a Refused.
        small.append('-# '+discord.utils.escape_markdown(' · '.join((name, kind, file, function, version[:7]))))
    return '\n'.join(['something in me keeps failing: '+'\nalso: '.join(told), *small])


def load(path):
    """What the owner was told and when. A missing or unreadable file reads as nothing told yet."""
    try:
        saved = json.loads(path.read_text())
        return {'at': float(saved['at']), 'faults': [str(fault) for fault in saved['faults']]}
    except (OSError, ValueError, TypeError, KeyError):
        return {'at': 0, 'faults': []}


async def check(fri):
    """Heartbeat stage: one DM a day at most, each fault once per live version. A DM that fails never fails the stage."""
    path, now, version = fri.data/'own-trouble.json', time.time(), os.getenv('FRI_RELEASE_SHA', 'development')
    if not TOLD:
        TOLD.update(load(path), tried=0)
    if 0 <= now-TOLD['at'] < DAY or 0 <= now-TOLD['tried'] < GAP:
        return
    new = {}
    for fault, times in SEEN.items():
        count = sum(at > now-DAY for at in times)
        slip = fault[0] == 'reply' and (fault[1] in ACTIONS or fault[1].isidentifier())  # Or only a type's name.
        if count >= (ENOUGH_SLIPS if slip else ENOUGH) and ' '.join((version, *fault)) not in TOLD['faults']:
            new[fault] = count
    new = dict(list(new.items())[:5])  # What fits one message; the rest goes the next day.
    if not new:
        return
    TOLD['tried'] = now
    try:
        owner = fri.get_user(fri.owner_id) or await fri.fetch_user(fri.owner_id)
        await owner.send(message(new, version), allowed_mentions=discord.AllowedMentions.none(), suppress_embeds=True)
        TOLD.update(at=now, faults=[*TOLD['faults'], *(' '.join((version, *fault)) for fault in new)][-200:])
        private_json(path, {'at': now, 'faults': TOLD['faults']})
    except Exception as exc:  # Held in memory if only the file failed; the release check reads the stages.
        LOG.warning('Own trouble not told or not saved: %s', type(exc).__name__)
