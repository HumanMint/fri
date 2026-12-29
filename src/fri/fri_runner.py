"""A bounded turn: tools return evidence, never authority for more tools."""

import asyncio
import re
from itertools import zip_longest

import discord

from . import feedback as commands
from .agent.tools import TOOLS
from .agent.tools.executor import UNAVAILABLE, Executor
from .agent.tools.text import HISTORY_SEARCH, WEB_REFINE
from .fri_actions import LOOKUPS
from .fri_chat import ChatResult
from .fri_errors import ControllerRejected, TurnUnreachable
from .fri_images import require_current as require_current_images
from .fri_outcomes import ACTIONS, Outcome, fallback, queued_ack
from .fri_outcomes import receipt as tool_receipt
from .gene_controls import control_text

MAX_STEPS, TIMEOUT = 8, 300  # Fri's own numbers.
ONCE = ('history_search', 'web_refine', 'work_save', 'forget')  # Every other tool stays on offer after a use.
ASK_IN_REPLY = 'Ask it in your reply instead.'
UNCONFIRMED = 'Completion was not confirmed. Do not claim success or retry automatically.'
FILLER = set('play queue put on add start some the a that this song track by for me us please pls can could you u hey yo fri '
             'gene it now next up'.split())


def only_play(text, argument):
    """Whether the message asks for nothing beyond that song. If unsure, no: the model is asked again."""
    return set(re.findall(r'\w+', re.sub(r'<@!?\d+>', ' ', text).casefold())) <= FILLER.union(re.findall(r'\w+', argument.casefold()))


def reads(kind):
    return kind in ('web_search', 'web_refine') or getattr(TOOLS.get(kind), 'read_only_after_history', False)


async def run(fri, actions, text, context, result):
    progress = {'steps': [], 'research': None, 'active': None}
    try:
        async with asyncio.timeout(TIMEOUT):
            return await _run(fri, actions, text, context, result, progress)
    except TimeoutError:
        if progress['active']:
            kind, named = progress['active']
            progress['steps'].append(tool_receipt(kind, {**named,
                'uncertain': 'The turn timed out while waiting for that step.'}))
        receipts = progress['steps']
        if receipts:
            return (ChatResult(reply=fallback(receipts), status='completed'), receipts, progress['research'])
        raise commands.UserFeedbackCheckFailure('That turn ran out of time. Saved work remains available; check its status before retrying an action.') from None


async def recheck(actions, context):
    """Before the model hears the turn again. A tool checks before it acts (Actions.execute) and the reply
    before it goes out, so only model calls need this. A ping's own check runs with the request's last checks,
    once Fri signed in (see Fri.chat_once)."""
    if context.get('image_sources') or context.get('image_declined'):  # Starts with a ping's own check (see fri_images.unchanged).
        await require_current_images(context, getattr(actions, 'event', None))


async def _run(fri, actions, text, context, result, progress):
    steps, research = progress['steps'], None
    executor, offered = Executor(), dict(context['actions'])
    initial, trace = dict(offered), []  # The turn's first offer, and each tool call so far for the model's next request.

    def history():
        return {'action_result': steps[-1], 'action_results': list(steps)}
    # An unprompted reply or an outside ping: each tool once, and nothing after an action or a step that didn't complete.
    brief = getattr(actions, 'ambient', False) or bool(getattr(getattr(actions, 'invitation', None), 'outside', False))
    limit = 4 if brief else MAX_STEPS
    continued = bool(getattr(actions, 'pending', None) or len((getattr(actions, 'conversation', None) or {}).get('message_burst', [])) > 1)
    for _ in range(limit):
        action = result.action
        if not action:
            break
        kind = action['kind']
        actions.web_attribution = None
        spec = TOOLS.get(kind)
        refused, kept = executor.check(action, offered) and UNAVAILABLE, dict(offered)
        # The controller holds no question for a message a command used. Still offered: a changed tool list costs the prompt cache.
        if kind == 'clarify' and any(step['kind'] == 'gene_command' for step in steps):
            refused = refused or ASK_IN_REPLY
        if kind == 'forget' and any(step.get('task_kind') for step in steps):
            refused = refused or 'Forgetting now would cancel the task just set.'
        if refused and (not steps or brief and any(step['kind'] == kind for step in steps)):
            if steps:
                return ChatResult(reply=fallback(steps), status='completed'), steps, research
            raise commands.UserFeedbackCheckFailure(UNAVAILABLE)
        named = {'action': action.get('action')} if kind == 'gene_command' else {}  # So a report can say which command.
        progress['active'] = kind, named
        images = len(context.get('images') or ())
        try:
            if refused:  # The rest of the job still goes on.
                raise ControllerRejected(refused)
            if (kind == 'gene_command' and action.get('action') in ('pause', 'resume', 'skip', 'stop')
                    and not getattr(actions, 'music_context', False)
                    and control_text(getattr(actions, 'message', '')) in ('pause', 'resume', 'skip', 'stop', 'unpause')):
                raise ControllerRejected('Ask whether they mean music playback when there is no recent music context.')
            receipt = await actions.execute(action)
        except TurnUnreachable as exc:  # The turn's outage (see Actions.fenced): earlier steps are still reported.
            if not steps or brief:
                raise
            steps.append(tool_receipt(kind, {**named, **({'error': str(exc)} if reads(kind) else {'uncertain': UNCONFIRMED})}))
            return ChatResult(reply=fallback(steps), status='completed'), steps, research
        except ControllerRejected as exc:
            receipt = {'blocked': str(exc)}
        except (commands.UserFeedbackCheckFailure, discord.HTTPException):
            receipt = {'uncertain': UNCONFIRMED}
        progress['active'] = None
        receipt = tool_receipt(kind, {**named, **receipt})
        looked = list(context.get('images') or ())[images:]
        offer_after = {}
        if kind == 'history_search' and receipt.get('remaining_searches', 0) > 0:
            offer_after['history_search'] = {**context['actions']['history_search'], 'description': HISTORY_SEARCH,
                'remaining_searches': receipt['remaining_searches']}
        fresh = None  # This step's research; the turn's own only once the early returns below are past, as before.
        if kind in ('web_search', 'web_refine', 'image_search') and all(receipt.get(k) for k in ('query', 'answer', 'sources', 'checked_at')):
            fresh = {k: receipt[k] for k in ('query', 'answer', 'sources', 'checked_at')}
            if research:
                both = fresh['sources']+research['sources']
                if kind == 'web_search':  # Another topic: taken in turn, so the cap leaves links from both.
                    both = [url for pair in zip_longest(fresh['sources'], research['sources']) for url in pair if url]
                fresh['sources'] = list(dict.fromkeys(both))[:8]
                if kind != 'web_search':
                    receipt['sources'] = fresh['sources']
        if kind == 'web_search' and (fresh or research):
            offer_after['web_refine'] = {'description': WEB_REFINE}
        steps.append(receipt)
        if receipt.get('clarification'):
            return ChatResult(reply=fallback(steps, receipt['clarification']['question']), status='completed',
                              clarification=receipt['clarification']), steps, research
        if kind == 'preview_voice' and not refused:
            preview = receipt.get('settings_preview')
            return ChatResult(reply=fallback(steps, 'Voice settings preview prepared. Nothing is saved until you click Apply.' if preview
                else '', 'voice settings: '), status='completed', settings_preview=preview, steps=steps), steps, research
        if receipt.get('post_preview'):
            return ChatResult(reply=fallback(steps, 'Post preview prepared. Nothing is sent until you click Send once.', 'post: '),
                status='completed', post_preview=receipt['post_preview'], steps=steps), steps, research
        if receipt.get('social_preview'):
            return ChatResult(reply=fallback(steps, 'Preview prepared. Nothing is scheduled or published until you confirm it.', 'card: '),
                status='completed', social_preview=receipt['social_preview'], steps=steps), steps, research
        if fresh:
            research = progress['research'] = fresh
        if brief or kind in ONCE:
            offered.pop(kind, None)
        offered.update(offer_after)
        if getattr(actions, 'search_count', 0) >= LOOKUPS:
            offered.pop('web_search', None), offered.pop('web_refine', None)
        if kind == 'history_search' or (receipt['outcome'] == Outcome.UNCERTAIN and not reads(kind)):
            offered = {key: value for key, value in offered.items() if getattr(TOOLS.get(key), 'read_only_after_history', False)}
            if getattr(getattr(actions, 'history', None), 'dm_request', None) is not None:
                offered = {}  # An own-DM search is the turn's only step.
        if (spec and spec.terminal) or (brief and (kind in ACTIONS and kind != 'work_save' or receipt['outcome'] != Outcome.COMPLETED)):
            offered = {}
        if refused and not brief:
            offered = kept
        # Reading private member evidence cannot become a persistent draft or a public post.
        if actions.private_evidence:
            offered = {key: value for key, value in offered.items()
                       if not (spec := TOOLS.get(key)) or not (spec.revoked_after_private_read or spec.persistent_write)}
        if len(steps) == limit:
            offered = {}
        # The turn's first message holds the first offer: only a new or changed entry repeats its details.
        named_only = {key: {} if initial.get(key) == value else value for key, value in offered.items()}
        trace.append({'call_id': result.tool_call_id, 'name': kind, 'args': {k: v for k, v in action.items() if k != 'kind'},
                      'receipt': receipt, 'remaining_actions': named_only, 'new_images': looked})
        await recheck(actions, context)
        if queued_ack(steps) and not continued and (brief or only_play(text, action['argument'])):  # Nothing left to word: the receipt is the reply.
            return ChatResult(reply=fallback(steps), status='completed'), steps, research
        try:
            result = await fri.chat_once(text, {**context, 'actions': offered, 'tool_trace': list(trace),
                                                'initial_tools': tuple(initial), 'initial_actions': initial, **history()})
        except commands.UserFeedbackCheckFailure:
            result = ChatResult(reply=fallback(steps), status='completed')
        if result.action and not offered:
            actions.web_attribution = None
            return ChatResult(reply=fallback(steps), status='completed'), steps, research
    if result.action:
        return ChatResult(reply=fallback(steps), status='completed'), steps, research
    if (result.status == 'completed' and result.response_kind == 'reply' and result.reply
            and any(queued_ack([step]) for step in steps)
            and not any(step.get('action') in ('now_playing', 'queue') and step['outcome'] == Outcome.COMPLETED for step in steps)
            and re.search(r'\bnow playing\b', result.reply, re.I)):
        result.reply = fallback(steps)  # Queued isn't playing.
    return result, steps, research
