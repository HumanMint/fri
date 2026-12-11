"""A bounded turn: tools return evidence, never authority for more tools."""

import asyncio

import discord

from . import feedback as commands
from .agent.tools import TOOLS
from .agent.tools.executor import UNAVAILABLE, Executor
from .agent.tools.text import HISTORY_SEARCH, WEB_REFINE
from .fri_chat import ChatResult
from .fri_errors import ControllerRejected, TurnUnreachable
from .fri_images import require_current as require_current_images
from .fri_outcomes import Outcome, fallback, queued_ack
from .fri_outcomes import receipt as tool_receipt
from .gene_controls import control_text

STEPS, TIMEOUT = (4), (300)  # Fri's own numbers.
MAX_STEPS = STEPS


async def run(fri, actions, text, context, result):
    progress = {'steps': [], 'research': None, 'active': None}
    try:
        async with asyncio.timeout(TIMEOUT):
            return await _run(fri, actions, text, context, result, progress)
    except TimeoutError:
        if progress['active']:
            kind = progress['active']
            progress['steps'].append(tool_receipt(kind, {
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
    last_action = {}
    for _ in range(MAX_STEPS):
        action = result.action
        if not action:
            break
        last_action = action
        kind = action['kind']
        actions.web_attribution = None
        spec = TOOLS.get(kind)
        if executor.check(action, offered, spec):
            if steps:
                return ChatResult(reply=fallback(steps), status='completed'), steps, research
            raise commands.UserFeedbackCheckFailure(UNAVAILABLE)
        progress['active'] = kind
        images = len(context.get('images') or ())
        try:
            if (kind == 'gene_command' and action.get('action') in ('pause', 'resume', 'skip', 'stop')
                    and not getattr(actions, 'music_context', False)
                    and control_text(getattr(actions, 'message', '')) in ('pause', 'resume', 'skip', 'stop', 'unpause')):
                raise ControllerRejected('Ask whether they mean music playback when there is no recent music context.')
            receipt = await actions.execute(action)
        except TurnUnreachable:
            raise  # The turn's outage, not this step's (see Actions.fenced).
        except ControllerRejected as exc:
            receipt = {'blocked': str(exc)}
        except (commands.UserFeedbackCheckFailure, discord.HTTPException):
            receipt = {'uncertain': 'Completion was not confirmed. Do not claim success or retry automatically.'}
        progress['active'] = None
        receipt = tool_receipt(kind, receipt)
        looked = list(context.get('images') or ())[images:]
        offer_after = {}
        if kind == 'history_search' and receipt.get('remaining_searches', 0) > 0:
            offer_after['history_search'] = {**context['actions']['history_search'], 'description': HISTORY_SEARCH,
                'remaining_searches': receipt['remaining_searches']}
        fresh = None  # This step's research; the turn's own only once the early returns below are past, as before.
        if kind in ('web_search', 'web_refine', 'image_search') and all(receipt.get(k) for k in ('query', 'answer', 'sources', 'checked_at')):
            if research:
                receipt['sources'] = list(dict.fromkeys(receipt['sources']+research['sources']))[:8]
            fresh = {k: receipt[k] for k in ('query', 'answer', 'sources', 'checked_at')}
        if kind == 'web_search' and (fresh or research):
            offer_after['web_refine'] = {'description': WEB_REFINE}
        steps.append(receipt)
        if receipt.get('clarification'):
            return ChatResult(reply=receipt['clarification']['question'], status='completed',
                              clarification=receipt['clarification']), steps, research
        if kind == 'preview_voice':
            preview = receipt.get('settings_preview')
            return ChatResult(reply='Voice settings preview prepared. Nothing is saved until you click Apply.' if preview
                else fallback(steps), status='completed', settings_preview=preview), steps, research
        if receipt.get('post_preview'):
            return ChatResult(reply='Post preview prepared. Nothing is sent until you click Send once.',
                status='completed', post_preview=receipt['post_preview']), steps, research
        if receipt.get('social_preview'):
            return ChatResult(reply='Preview prepared. Nothing is scheduled or published until you confirm it.',
                status='completed', social_preview=receipt['social_preview']), steps, research
        if fresh:
            research = progress['research'] = fresh
        offered.pop(kind, None)
        offered.update(offer_after)
        if kind == 'history_search':
            offered = {key: value for key, value in offered.items() if getattr(TOOLS.get(key), 'read_only_after_history', False)}
            if getattr(getattr(actions, 'history', None), 'dm_request', None) is not None:
                offered = {}  # An own-DM search is the turn's only step.
        if (spec and spec.terminal) or receipt['outcome'] != Outcome.COMPLETED:
            offered = {}
        # Reading private member evidence cannot become a persistent draft or a public post.
        if actions.private_evidence:
            offered = {key: value for key, value in offered.items()
                       if not (spec := TOOLS.get(key)) or not (spec.revoked_after_private_read or spec.persistent_write)}
        if len(steps) == MAX_STEPS:
            offered = {}
        trace.append({'call_id': result.tool_call_id, 'name': kind, 'args': {k: v for k, v in action.items() if k != 'kind'},
                      'receipt': receipt, 'remaining_actions': dict(offered), 'new_images': looked})
        await recheck(actions, context)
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
    pin_ack = False
    if len(steps) == 2 and getattr(actions, 'public', False):
        read, play = steps
        argument = last_action.get('argument')
        pin_ack = (read.get('kind') == 'read_recent' and read.get('outcome') == Outcome.COMPLETED
                   and read.get('channel_id') == str(actions.channel) and read.get('window') == 'pins'
                   and any(row.get('pinned') is True for row in read.get('messages', []))
                   and isinstance(argument, str) and bool(argument.strip()) and queued_ack([play])
                   and control_text(actions.message) == control_text(f'play {argument} from the pinned post'))
    continued = bool(getattr(actions, 'pending', None) or len((getattr(actions, 'conversation', None) or {}).get('message_burst', [])) > 1)
    if (result.status == 'completed' and result.response_kind == 'reply' and result.reply
            and (pin_ack or queued_ack(steps)) and not continued):
        result.reply = fallback(steps)
    return result, steps, research
