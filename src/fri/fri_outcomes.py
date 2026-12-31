"""Typed tool evidence and truthful replies that do not depend on another model."""

import re
from enum import Enum

from .agent.tools.executor import UNAVAILABLE
from .fri_links import EMPTY, SPACE, link_posts, linked
from .fri_memory import clip, units
from .fri_notices import notice_text
from .gene_controls import COMMANDS
from .privacy import clean

LIMIT = 1800  # UTF-16 units, as Discord counts a message's length.
# Every action of a turn is reported, whatever its outcome, by this name.
ACTIONS = {'work_save': 'saved work', 'schedule_task': 'reminder', 'cancel_task': 'cancel', 'remember': 'note', 'forget': 'forget',
           'gene_command': 'command', 'open_thread': 'thread', 'make_poll': 'poll', 'pin_message': 'pin'}
MADE = {'open_thread': 'opened the thread', 'make_poll': 'posted the poll', 'pin_message': 'pinned it'}
GAP, WORD = re.compile(f'[{SPACE}]'), re.compile(f'[^{SPACE}]*')
# What a cut never splits. Only a code block (group 1) may be cut, at a line's end, and is closed again.
WHOLE = re.compile(r'(```).*?(?:```|\Z)|`[^`\n]+`|\[[^\[\]\n]{0,300}\]\( *<?https?://[^)\n]{0,2000}\)|<[^<>\n]{1,100}>|https?://[^\s|]+', re.S)
EDGE = re.compile(f'(?=[{SPACE}])|(?<=[。！？，、])')
SENTENCE = re.compile(r'(?<!\be\.g)(?<!\bi\.e)[.!?…。！？][)"\'”’*_~|\]]*$')
HEADING = re.compile(r'#+ .*|(\d+\. )?\*\*[^*]+\*\*|.*:\**|\W*\d+\.')  # Or a list's bare number: no place to end.


class Outcome(str, Enum):
    COMPLETED = 'completed'
    REJECTED = 'rejected'
    FAILED = 'failed'
    UNCERTAIN = 'uncertain'


def receipt(kind, value):
    """Keep existing evidence fields while making completion semantics explicit."""
    result = {**value, 'kind': kind}
    if kind == 'cancel_task' and result.get('state') not in (None, 'cancelled'):
        state = result['state']
        result['blocked'] = ("The task is already being sent; cancellation cannot undo that send."
                             if state == 'sending' else f'The task is already {state}; it was not cancelled.')
    if result.get('blocked'):
        outcome = Outcome.REJECTED
    elif result.get('uncertain'):
        outcome = Outcome.UNCERTAIN
    elif result.get('error'):
        outcome = Outcome.FAILED
    elif kind == 'gene_command' and not result.get('output'):
        outcome = Outcome.UNCERTAIN
        result['uncertain'] = 'Gene returned no confirmed result. Check the player before retrying.'
    else:
        outcome = Outcome.COMPLETED
    result['outcome'] = outcome.value
    return result


def queued_ack(receipts):
    """Recognize only the confirmed, single-track Red queue acknowledgement."""
    if len(receipts) != 1:
        return False
    result = receipts[0]
    output = result.get('output')
    return (
        result.get('kind') == 'gene_command'
        and result.get('action') == 'play'
        and result.get('done') is True
        and result.get('outcome') == Outcome.COMPLETED
        and isinstance(output, str)
        and output.splitlines()[:1] == ['Track Enqueued']
    )


def last_run(receipts):
    """The last step that wasn't refused unrun (withdrawn or a repeat), or the last if all were."""
    return next((r for r in reversed(receipts) if r.get('blocked') != UNAVAILABLE), receipts[-1])


def report(receipts, say):
    """What `say` says of each action, the last step and the last that ran, in order, each named once there are several."""
    told = [r for r in receipts if r['kind'] in ACTIONS or r is receipts[-1] or r is last_run(receipts)]
    if len(told) == 1:
        return [say(told[0])]
    names = [r['kind'] == 'gene_command' and r.get('action') in COMMANDS and r['action'] or
             ACTIONS.get(r['kind'], 'lookup' if r['kind'].startswith('web_') else 'check') for r in told]
    return [f'{name}: {say(r)}' for name, r in zip(names, told)]


def fallback(receipts, ending='', label=''):
    """Never infer playback, publish a private read, or repeat a side effect. A post link in it (Gene's output, a search
    answer) goes out only if the receipts showed it as a source, as with the model's own reply (see fri_links).
    `ending`: the last step's own words (a question, or a card, also as Discord is sent it), never cut, labelled only after an earlier action."""
    evidence = {'action_results': receipts}
    lines = report(receipts, lambda r: link_posts(one(r), evidence))
    if ending:
        if len(lines) <= 1:
            return ending
        lines.pop()
        ending = f'\n{label}{ending}'
    if units(text := '\n'.join(lines)+ending) <= LIMIT:
        return text
    share = max(0, (LIMIT-units(ending))//len(lines) - (len(lines) > 1))  # Each its part, so a long result can't cut off a later one.
    return '\n'.join(fit(line, evidence, share) for line in lines)+ending


def fit(text, evidence, limit=LIMIT):
    """At most `limit` UTF-16 units, as Discord counts them: an emoji counts two (fri #223). The cut falls between
    links, never through one, since part of a post link can name another post, and what's left is filtered again.
    A word holding a link goes whole, the reply's first one too (fri #231): with nothing before it, the reply says it
    can't link it, as link_posts does when only a dropped link was there."""
    budget = limit
    while units(text) > limit:
        cut = start = len(clip(text, budget))
        while start and not GAP.match(text, start-1):
            start -= 1
        if linked(text, start, WORD.match(text, cut).end()):
            if not text[:start].strip():
                return EMPTY
            cut = start  # A word holding a link goes whole.
        text, budget = link_posts(text[:cut].rstrip(), evidence), budget-2
    return text


def shorten(text, limit=LIMIT):
    """The model's words in at most `limit` UTF-16 units: up to the last line or sentence that fits, or the last word if
    that would lose over half. An endless word is cut; '' when only part of a link or code line would fit."""
    if units(text) <= limit:
        return text
    room, held, best = len(clip(text, limit)), list(WHOLE.finditer(text, 0, limit+2400)), (False, 0, '')  # Past the longest link.
    plain = WHOLE.sub(lambda m: ' '*len(m[0]), text[:limit+2400])+text[limit+2400:]  # Bars in code open no spoiler.
    for cut in (edge.start() for edge in EDGE.finditer(text, 0, room+1) if edge.start() <= room):
        kept, inside = text[:cut].rstrip(), next((m for m in held if m.start() < cut < m.end()), None)
        if inside and not (inside[1] and text[cut] == '\n' and '\n' in kept[inside.start():]):
            continue
        spoiler = plain[:cut].count('||') % 2 and '||' in plain[cut:]  # Opened here, so closed here.
        if spoiler and kept.endswith('||'):
            continue
        good = (cut >= room//2 and not HEADING.fullmatch(kept.rsplit('\n', 1)[-1])
                and (text[cut] == '\n' or bool(SENTENCE.search(kept[-8:]))))
        kept += ('\n```' if inside else '')+('||' if spoiler else '')
        best = max(best, (good, cut, kept)) if units(kept) <= limit else best
    return best[2] or text[:next((m.start() for m in held if m.start() < room < m.end()), room)]


def one(last):
    """Render only typed evidence, without the final model's proposed wording."""
    outcome = last['outcome']
    if outcome == Outcome.REJECTED:
        return 'that step was rejected: '+notice_text(clean(str(last['blocked']), 1200))
    if outcome == Outcome.FAILED:
        return 'that check failed: '+notice_text(clean(str(last['error']), 1200))
    if outcome == Outcome.UNCERTAIN:
        return ('not sure that went through. '+notice_text(clean(str(last.get('uncertain', '')), 1000))+
                ' it was not retried, so check it before asking again.')
    kind = last['kind']
    if kind == 'gene_command':
        lines = [line for line in clean(str(last['output']), 1600).splitlines() if line.strip()]
        if lines[:1] == ['Track Enqueued'] and len(lines) >= 2:
            return f'queued {lines[1]} ({lines[2]}).' if len(lines) > 2 else f'queued {lines[1]}.'
        if last.get('action') == 'volume' and lines[:1] == ['Volume:'] and len(lines) >= 2:
            return ' '.join([f"volume's at {lines[1]} now.", *lines[2:3]]).lower()
        return 'gene returned:\n'+clean(str(last['output']), 1600)
    if kind == 'work_save':
        return f"saved your work at version {last.get('version', 'confirmed')} ({last.get('state', 'saved')})."
    if kind == 'schedule_task':
        return f"scheduled that {last.get('task_kind', 'task')} for {last.get('due_discord', 'then')}."
    if kind == 'cancel_task' and last.get('state') == 'cancelled':
        return 'task cancelled.'
    if kind in ('remember', 'forget'):
        return 'noted.' if kind == 'remember' else 'forgot that one.'
    if kind in MADE:
        return f"{MADE[kind]}: {last['url']}"
    if kind in ('web_search', 'web_refine', 'web_sources') and last.get('answer'):
        return clean(str(last['answer']), 1700)
    if kind == 'image_search' and last.get('image_status') == 'prepared':
        return 'found one that fits.'
    return 'that check completed but i lost my words explaining it. nothing was repeated, so ask me where it’s at.'


def unrecorded(receipts, *, reason='i couldn’t save this chat record.'):
    """A failed privacy/revision write must not hide an already known side effect.

    Do not quote read results or controller details here: the failed write may be
    a concurrent privacy/access rejection, rather than a temporary outage.
    """
    def say(item):
        if item['outcome'] != Outcome.COMPLETED:
            return {'rejected': 'that step was rejected.', 'failed': 'that check failed.',
                    'uncertain': 'completion is uncertain.'}[item['outcome']]
        if item['kind'] in MADE:
            return f"i {MADE[item['kind']]}."
        return {'work_save': f"your work was saved at version {item.get('version')}.",
                'schedule_task': 'your task was scheduled.', 'cancel_task': 'the task was cancelled.',
                'remember': 'that note was saved.', 'forget': 'that note was removed.',
                'gene_command': 'gene returned a confirmed command result.'}.get(item['kind'], 'that check completed.')
    lines = report(receipts, say)
    lines.append(notice_text(reason)+' no action was repeated; check current status before repeating an action.')
    return '\n'.join(lines)[:1800]
