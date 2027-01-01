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
ENOUGH, ENOUGH_SLIPS = 3, 6  # Told at this count; the second is for the model's ordinary slips.
SLIPS = {'JSONDecodeError', 'More than one tool call', 'Exactly one tool call at a time', 'A tool call without its stop',
         'Invalid or unavailable action'}
# Someone else's trouble: the controller away or refusing, Discord, the network, a timeout.
OUTSIDE = (UserFeedbackCheckFailure, discord.DiscordException, httpx.HTTPError, aiohttp.ClientError, ConnectionError, TimeoutError)
STAGES = {'presence': 'updating my status', 'channel_withdrawals': 'taking back messages from closed channels',
          'posts': 'sending planned posts', 'reminders': 'sending reminders', 'tasks': 'running planned tasks',
          'reports': 'sending you my reports', 'attention': 'following the chat', 'fixes': 'telling people about fixes',
          'memes': 'checking for new memes', 'summary_rechecks': 'rechecking what i remember about people'}
REASONS = {  # Why a reply was thrown away, by ChatResult.detail.
    'Invalid reply shape': 'the answer came in a form i can\'t send.',
    'Invalid notes': 'the notes that came with it were in the wrong form.',
    'Only a completed text exchange can allow a shortcut': 'a marker in the answer was in the wrong form.',
    'This turn needs a text response or action': 'it was only a reaction where words were needed.',
    'Invalid draft once its links are checked': 'the request in it didn\'t fit anymore once i had checked its links.',
    'Invalid or unavailable action': 'the model asked for something i can\'t do there.',
    'More than one tool call': 'the model tried to do several things at once.',
    'Exactly one tool call at a time': 'the model tried to do several things at once.',
    'A tool call without its stop': 'the model asked for something but didn\'t finish asking.',
    'JSONDecodeError': 'the model\'s answer wasn\'t readable.'}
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
        what, why = f'i had to throw away at least {count} replies today.', 'i can\'t tell from here.'
        if kind == 'reply':
            why = REASONS.get(reason, why)
        else:
            what = f"{STAGES.get(kind, 'one of my background checks')} broke at least {count} times today."
        told.append(f'{what}\nwhy: {why}')
        name = reason if reason.isidentifier() else 'Refused'  # A fixed text is always a Refused.
        small.append('-# '+discord.utils.escape_markdown(' · '.join((name, file, function, version[:7]))))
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
        enough = ENOUGH_SLIPS if fault[0] == 'reply' and fault[1] in SLIPS else ENOUGH
        if count >= enough and ' '.join((version, *fault)) not in TOLD['faults']:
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
