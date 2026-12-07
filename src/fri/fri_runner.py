"""A bounded turn: tools return evidence, never authority for more tools."""

import asyncio
import uuid

import discord

from . import feedback as commands
from .agent.tools import registry, runner
from .agent.tools.executor import UNAVAILABLE, Executor, bind, turn_audience
from .agent.tools.records import ToolCall, ToolResult, Transcript, unwrapped, wrap_step
from .agent.tools.text import WEB_REFINE
from .fri_chat import ChatResult
from .fri_errors import ControllerRejected, TurnUnreachable
from .fri_images import require_current as require_current_images
from .fri_outcomes import Outcome, fallback, queued_ack
from .fri_outcomes import receipt as tool_receipt
from .gene_controls import control_text, requested
from .kernel.evidence import Fixed
from .kernel.ids import UserId

STEPS, TIMEOUT = Fixed(4), Fixed(300)  # Fri's own numbers.
STEP_NUMBERS = (Fixed(1), Fixed(2), Fixed(3), Fixed(4))
MAX_STEPS = STEPS.text
PREVIEWS = ('settings_preview', 'post_preview', 'social_preview')


async def run(fri, actions, text, context, result):
    progress = {'steps': [], 'research': None, 'active': None}
    try:
        async with asyncio.timeout(TIMEOUT.text):
            return await _run(fri, actions, text, context, result, progress)
    except TimeoutError:
        if progress['active']:
            call, effect = progress['active']
            progress['steps'].append((call, _result(call, tool_receipt(call.name, {
                'uncertain': 'The turn timed out while waiting for that step.'}), effect)))
        receipts = [done.evidence for _, done in progress['steps']]
        if receipts:
            return (ChatResult(reply=fallback(receipts), status='completed'), receipts, progress['research'])
        raise commands.UserFeedbackCheckFailure('That turn ran out of time. Saved work remains available; check its status before retrying an action.') from None


async def recheck(actions, context):
    """Before the model hears the turn again. A tool checks before it acts (Actions.execute) and the reply
    before it goes out, so only model calls need this. A ping's own check runs with the request's last checks,
    once Fri signed in (see Fri.chat_once)."""
    if context.get('image_sources') or context.get('image_declined'):  # Starts with a ping's own check (see fri_images.unchanged).
        await require_current_images(context, getattr(actions, 'event', None))


def _result(call, receipt, effect=None, confirmation=None, offer_after=None):
    return ToolResult(call.call_id, Outcome(receipt['outcome']), receipt, None, effect, confirmation, offer_after)


def _confirmation(actions, call, receipt):
    """A prepared payload's confirmation, bound to its digest and to the member asked."""
    for key in PREVIEWS:
        if receipt.get(key):
            try:
                audience = turn_audience(actions.public, actions.channel, actions.user)
                return bind(call.name, audience, receipt[key], audience.member or UserId(str(actions.user)))
            except (AttributeError, ValueError, TypeError):
                return None  # A place the kernel can't type, or a payload it can't hash: nothing to bind.
    return None


async def _run(fri, actions, text, context, result, progress):
    steps, research = progress['steps'], None
    turn_id = context.get('turn_id') or uuid.uuid4().hex
    executor, offered = Executor(turn_id), dict(context['actions'])
    specs = {spec.name: spec for spec in registry()}

    def receipts():
        return [done.evidence for _, done in steps]

    def transcript():
        return Transcript(tuple(steps), frozenset((context.get('fence') or {}).get('read_ids', ())))

    def history():
        # The transcript, and its rendering too: the compat suite's stand-ins for chat_once read the keys directly.
        return {'transcript': transcript(), 'action_result': receipts()[-1], 'action_results': receipts()}
    for number in range(1, MAX_STEPS+1):
        action = result.action
        if not action:
            break
        kind = action['kind']
        actions.web_attribution = None
        call = ToolCall(f'{turn_id}:{number}', turn_id, STEP_NUMBERS[number-1], kind,
                        wrap_step({key: value for key, value in action.items() if key != 'kind'}),
                        (result.provider or '', result.model or context.get('model') or ''))
        spec = specs.get(kind)
        refusal = executor.check(call, offered, transcript().read_ids, spec)
        if refusal:
            if steps:
                return ChatResult(reply=fallback(receipts()), status='completed'), receipts(), research
            raise commands.UserFeedbackCheckFailure(UNAVAILABLE.text)
        effect = executor.effect_id(call)
        if kind == 'gene_command' and not actions.command_requested(action):
            receipt = tool_receipt(kind, {'blocked': 'The music request expired or was not requested in this conversation. Ask briefly for a fresh complete request.'})
            declined = _result(call, receipt, effect)
            steps.append((call, declined))
            executor.record(call, declined)
            await recheck(actions, context)
            try:
                result = await fri.chat_once(text, {**context, 'actions': {}, **history()})
            except commands.UserFeedbackCheckFailure:
                result = ChatResult(reply=fallback(receipts()), status='completed')
            if not result.action:
                return result, receipts(), research
            return ChatResult(reply=fallback(receipts()), status='completed'), receipts(), research
        progress['active'] = call, effect
        try:
            receipt = await (runner(kind)(actions, action) if spec else actions.execute(action))
        except TurnUnreachable:
            raise  # The turn's outage, not this step's (see Actions.fenced).
        except ControllerRejected as exc:
            receipt = {'blocked': str(exc)}
        except (commands.UserFeedbackCheckFailure, discord.HTTPException):
            receipt = {'uncertain': 'Completion was not confirmed. Do not claim success or retry automatically.'}
        progress['active'] = None
        receipt = tool_receipt(kind, receipt)
        offer_after = {}
        if kind == 'history_search' and receipt.get('remaining_searches', 0) > 0:
            offer_after['history_search'] = {**context['actions']['history_search'],
                'remaining_searches': receipt['remaining_searches']}
        fresh = None  # This step's research; the turn's own only once the early returns below are past, as before.
        if kind in ('web_search', 'web_refine', 'image_search') and all(receipt.get(k) for k in ('query', 'answer', 'sources', 'checked_at')):
            if research:
                receipt['sources'] = list(dict.fromkeys(receipt['sources']+research['sources']))[:8]
            fresh = {k: receipt[k] for k in ('query', 'answer', 'sources', 'checked_at')}
        if kind == 'web_search' and (fresh or research):
            offer_after['web_refine'] = {'description': WEB_REFINE}
        done = _result(call, receipt, effect, _confirmation(actions, call, receipt), offer_after or None)
        steps.append((call, done))
        executor.record(call, done)
        if receipt.get('clarification'):
            return ChatResult(reply=receipt['clarification']['question'], status='completed',
                              clarification=receipt['clarification']), receipts(), research
        if kind == 'preview_voice':
            preview = receipt.get('settings_preview')
            return ChatResult(reply='Voice settings preview prepared. Nothing is saved until you click Apply.' if preview
                else fallback(receipts()), status='completed', settings_preview=preview), receipts(), research
        if receipt.get('post_preview'):
            return ChatResult(reply='Post preview prepared. Nothing is sent until you click Send once.',
                status='completed', post_preview=receipt['post_preview']), receipts(), research
        if receipt.get('social_preview'):
            return ChatResult(reply='Preview prepared. Nothing is scheduled or published until you confirm it.',
                status='completed', social_preview=receipt['social_preview']), receipts(), research
        if fresh:
            research = progress['research'] = fresh
        offered.pop(kind, None)
        offered.update(done.offer_after or {})
        if kind == 'history_search':
            from .fri_history_search import READ_ONLY_AFTER_HISTORY
            offered = {key: value for key, value in offered.items() if key in READ_ONLY_AFTER_HISTORY}
        if (spec and spec.terminal) or receipt['outcome'] != Outcome.COMPLETED:
            offered = {}
        # Reading private member evidence cannot become a persistent draft or a public post.
        if kind in ('read_recent', 'learning_overview', 'run_learning', 'history_search'):
            offered.pop('work_save', None)
            offered.pop('prepare_post', None)
            offered.pop('clarify', None)
            offered.pop('reminder_prepare', None)
            offered.pop('plan_prepare', None)
            offered.pop('reminder_cancel', None)
            if getattr(actions, 'invitation', None):
                offered.pop('image_search', None)
        if len(steps) == MAX_STEPS:
            offered = {}
        await recheck(actions, context)
        try:
            result = await fri.chat_once(text, {**context, 'actions': offered, **history()})
        except commands.UserFeedbackCheckFailure:
            result = ChatResult(reply=fallback(receipts()), status='completed')
        if result.action and not offered:
            actions.web_attribution = None
            return ChatResult(reply=fallback(receipts()), status='completed'), receipts(), research
    if result.action:
        return ChatResult(reply=fallback(receipts()), status='completed'), receipts(), research
    pin_ack = False
    if len(steps) == 2 and getattr(actions, 'public', False):
        read, play = receipts()
        argument = unwrapped(steps[-1][0].args.get('argument'))
        pin_ack = (read.get('kind') == 'read_recent' and read.get('outcome') == Outcome.COMPLETED
                   and read.get('channel_id') == str(actions.channel) and read.get('window') == 'pins'
                   and any(row.get('pinned') is True for row in read.get('messages', []))
                   and isinstance(argument, str) and bool(argument.strip()) and queued_ack([play])
                   and control_text(actions.message) == control_text(f'play {argument} from the pinned post'))
    if (result.status == 'completed' and result.response_kind == 'reply' and result.reply
            and (pin_ack or queued_ack(receipts())) and not actions.pending and requested(actions.message, 'play')):
        result.reply = fallback(receipts())
    return result, receipts(), research
