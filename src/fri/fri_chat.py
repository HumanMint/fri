"""Conversation with bounded harness actions, on the ChatGPT plan (official OAuth) or Claude's API (see fri_provider)."""

import asyncio
import contextlib
import hashlib
import importlib
import json
import logging
import os
import re
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone

import httpx

from .agent.tools import TOOLS
from .agent.tools.schema import claude_clean, claude_tools, openai_tools, validate_args
from .fri_links import EMPTY as LINK_EMPTY
from .fri_links import link_posts
from .fri_memory import CATEGORIES, units
from .fri_outcomes import shorten
from .fri_own_trouble import note
from .fri_provider import BACKUPS, TIERS, Failover, call, cost_micros, keyed, route
from .fri_times import ASK as TIME_ASK
from .fri_times import prose, render_tree, said_at
from .fri_times import render as render_times
from .persona.assemble import LegacyTurn, Role, assemble
from .privacy import clean, model_json
from .state.fri_responses import KINDS, REACTIONS, acknowledgment_allowed, validate_response
from .subscription import RESOURCE, SubscriptionError

# Allow the 30s connect and 300s read timeouts, but bound streams that keep sending forever.
MODEL_DEADLINE = 360
# Replies' Claude model on the tier map (the owner panel names it); fri_provider.route picks the one used.
CLAUDE_MODEL = 'claude-opus-5-6'
# With lessons: the models a refused request may go to, all of Anthropic's permitted ones that take a system message in
# `messages`. Where 'default' leads isn't published, and Sonnet 5 rejects that message; so Sonnet 5.5, with only that one, has none.
LESSON_FALLBACKS = {'claude-opus-5-6': ('claude-opus-5-5', 'claude-opus-5', 'claude-opus-4-8'),
                    'claude-opus-5-5': ('claude-opus-5', 'claude-opus-4-8'), 'claude-sonnet-5-6': ('claude-sonnet-5-5',)}
CLAUDE_LATCH = 15 * 60  # After a billing or auth failover, Claude is skipped this long rather than failing every call.
# Parts of OpenAI's codes for a key out of credit or over its limit; a failed stream also fails over on 'rate_limit'.
OPENAI_LIMITS = ('usage_limit', 'spend_limit', 'credit_balance', 'insufficient_quota')
CACHE_RETRY = 3600  # After a failure the plan's cache hint may have caused, it's left off this long.
LOG = logging.getLogger(__name__)
# What members see when a reply fails. Each says nothing went out.
RATE_LIMITED = 'mint’s ai wallet is tapped out for now, plan or rate limit. check usage or try me again later.'
UNREADABLE = 'my reply came out garbled, so nothing got sent. try me again.'
CUT_OFF = 'lost the connection mid-reply, so nothing got sent. try me again.'
FIZZLED = 'that one fizzled on my end, nothing got sent. try again in a sec.'
IMAGE_LINK = 'couldn’t load that image on my end, so nothing got sent. attach it again.'
REFUSED = 'gonna pass on that one.'


# A tool call is the model's way to act, so the reply has no action of its own.
REPLY_SCHEMA = {'type': 'object', 'properties': {
          'response_kind': {'type': 'string', 'enum': list(KINDS)},
          'allow_closing': {'type': 'boolean'},
          'reaction': {'type': ['string', 'null'], 'enum': [None, *REACTIONS]},
          'reply': {'type': 'string'},
          'request_draft': {'type': ['string', 'null']},
          'notes': {'type': 'array', 'items': {'type': 'object', 'properties': {
              'category': {'type': 'string', 'enum': list(CATEGORIES)}, 'evidence': {'type': 'string'}},
              'required': ['category', 'evidence'], 'additionalProperties': False}}},
          'required': ['response_kind', 'allow_closing', 'reaction', 'reply', 'request_draft', 'notes'], 'additionalProperties': False}


def request_view(row):
    """A controller request row with its times as dates, like every other time the model sees.

    Gene ends an unfinished request whose text a privacy change removed as rejected, with withdrawn set.
    The model reads that state as the owner's decision, so the row says withdrawn instead. An owner's
    earlier rejection looks the same once a privacy change removes the text, so the instructions claim
    neither: withdrawn, never "the owner didn't turn it down".
    """
    view = {key: datetime.fromtimestamp(value, timezone.utc).isoformat(timespec='seconds')
            if key in ('created', 'updated') and isinstance(value, (int, float)) else value
            for key, value in row.items()}
    if view.get('withdrawn') and view.get('state') == 'rejected':
        view['state'] = 'withdrawn'
        del view['withdrawn']
    return view


def shows_links(context):
    """Whether this request shows a link card's text or picture: on a row, a reply target, a read's
    results, the current message, or an inspected image."""
    def found(value):
        if isinstance(value, dict):
            return bool(value.get('link_cards')) or value.get('still') == 'link preview' or any(map(found, value.values()))
        return isinstance(value, (list, tuple)) and any(map(found, value))
    return bool(context.get('target_cards') or context.get('message_link_cards')) or found(
        [context.get(key) for key in ('invited_context', 'action_result', 'action_results', 'inspected_images')]
        + [[step['receipt'] for step in context.get('tool_trace') or ()]])


def carded(row, cards, reactions=None):
    """A reply target with its ephemeral link cards and reaction counts, kept beside the evidence rows."""
    found = (cards or {}).get(str((row.get('source') or {}).get('id'))) if isinstance(row, dict) else None
    view = {**row, 'link_cards': found} if found else row
    counts = (reactions or {}).get(str((row.get('source') or {}).get('id'))) if isinstance(row, dict) else None
    return {**view, 'reactions': counts} if counts else view


def iso(value):
    """An epoch as the UTC date the model reads, or None for one that isn't a time."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        return datetime.fromtimestamp(value, timezone.utc).isoformat(timespec='seconds')
    except (OverflowError, OSError, ValueError):
        return None


def recent_view(row):
    """A live-view row with when it was heard as a date: "tomorrow at 8" resolves against it."""
    view = {k: v for k, v in row.items() if k != 'provenance'}
    if isinstance(view.get('at'), (int, float)):
        view['at'] = iso(view['at'])
    return view


def posted_view(row):
    """A post they replied to, linked or sent in their burst, with when it was posted, from its Discord id."""
    source = row.get('source') if isinstance(row, dict) else None
    if (not isinstance(source, dict) or 'at' in source or source.get('kind') != 'discord_message'
            or not re.fullmatch(r'[0-9]{1,25}', str(source.get('id', '')))):
        return row
    at = iso(((int(source['id']) >> 22)+1420070400000)/1000)
    return {**row, 'source': {**source, 'at': at}} if at else row


def loops_view(loops, source=None):
    """The controller's open loops with times as dates, and reminder text cut down like other quoted words.

    Each one already belongs to this conversation: the controller sends reminders only in their DM, saved
    work only where it was saved, and game-night cards only in their channel, with the card's counts. A /fri
    panel is private too, so its empty reminder list becomes null: reminders never show there.
    """
    dm = (source or {}).get('kind') == 'discord_message' and (source or {}).get('guild_id') is None
    reminders, saved_work, game_nights, tasks = (loops.get(kind) for kind in ('reminders', 'saved_work', 'game_nights', 'tasks'))
    return {'reminders': None if reminders is None or not dm else
                [{**row, 'text': str(row.get('text', ''))[:300], 'due': iso(row.get('due'))} for row in reminders],
            **({} if tasks is None else {'tasks': [{**row, 'text': str(row.get('text', ''))[:300], 'due': iso(row.get('due'))}
                                                   for row in tasks]}),
            'saved_work': None if saved_work is None else
                [{**row, 'updated': iso(row.get('updated'))} for row in saved_work],
            'game_nights': None if game_nights is None else
                [{**row, 'options': [iso(value) for value in row['options']], 'chosen': iso(row.get('chosen'))}
                 for row in game_nights]}


def submittable(draft):
    """Whether a request draft fits its preview (4000 characters) and is one the controller takes: 5 characters or
    more once cleaned as it cleans them, stripped (fri #209)."""
    return len(draft) <= 4000 and len(clean(draft)) >= 5


@dataclass
class ChatResult:
    reply: str = ''
    draft: str | None = None
    status: str = 'interrupted'
    counters: dict = field(default_factory=dict)
    error: str = ''
    notes: list = field(default_factory=list)
    action: dict | None = None
    tool_call_id: str | None = None  # The provider's id for the tool call that made action.
    settings_preview: dict | None = None
    post_preview: dict | None = None
    social_preview: dict | None = None
    steps: list = field(default_factory=list)  # A card's turn, for the earlier actions shown above it (see fri_outcomes.fallback).
    clarification: dict | None = None
    memory_scope: dict | None = None
    response_kind: str = 'reply'
    reaction: str | None = None
    allow_closing: bool = False
    media: object = None  # Trusted ephemeral bytes only; never parsed from model output or stored.
    turn: dict | None = None  # Staged /chat/turn record, saved only after Discord accepts delivery.
    echo: dict | None = None  # Delivered reply text and provenance for the shared channel view.
    shown: set = field(default_factory=set)  # Live-view message IDs the model saw; a delete withholds it.
    # The channel withdrawals' generation its saved context was read at: one accepted since withholds it (see
    # ChannelWithdrawals.moved, Sol round 3 of #372). None: nothing saved was read for it.
    channels: int | None = None
    forgotten_baseline: tuple | None = None  # (erasures, revision) once the turn's own forget tool erased: the one change it absorbs.
    # The model and effort this attempt asked for (Claude's: the model that answered).
    model: str | None = None
    effort: str | None = None
    provider: str | None = None  # 'chatgpt' or 'claude', whichever this attempt went to.
    cost_micros: int | None = None  # This attempt's API price; unknown on the plan.
    failover: str | None = None  # 'refusal': Claude declined it, recorded with the attempt's usage.
    detail: str = ''  # Why parse_reply refused the model's output: a fixed reason, never its content.
    elapsed_ms: int | None = None  # How long respond took, for evals.
    llm_ttft_ms: float | None = None  # The provider's request to its first output, and to its end (see Fri.chat_once).
    llm_total_ms: float | None = None


OUTPUT_EVENTS = ('response.output_', 'response.content_part.', 'response.reasoning', 'response.refusal.',
                 'response.function_call')


def cache_key(source):
    """Keep one channel's calls on the same prompt cache. Only a hash of the channel id leaves Fri."""
    channel = (source or {}).get('channel_id')
    return 'fri-chat-'+hashlib.sha256(str(channel).encode()).hexdigest()[:32] if channel else None


def usage(response):
    data = response.get('usage') or {}
    return {'input_tokens': data.get('input_tokens'), 'output_tokens': data.get('output_tokens'),
            'cached_input_tokens': (data.get('input_tokens_details') or {}).get('cached_tokens'),
            'reasoning_output_tokens': (data.get('output_tokens_details') or {}).get('reasoning_tokens')}


async def openai_failover(chat, response, paid):
    """The Failover reason for a refused OpenAI request, or None when the request itself was at fault. `paid`: it went
    out on the API key, whose own refusals chat.openai_refused keeps for the owner. The body is never kept or logged."""
    status, code = response.status_code, ''
    if paid and status == 429:
        with contextlib.suppress(Exception):  # Unreadable: an ordinary rate limit.
            async with asyncio.timeout(5):
                code = str(json.loads(await response.aread())['error']['code'])
    if paid and (status in (401, 403) or any(part in code for part in OPENAI_LIMITS)):
        chat.openai_refused = {'reason': 'limit' if status == 429 else 'auth', 'at': time.time()}
        return 'usage_limit' if status == 429 else 'auth'
    return 'rate_limited' if status == 429 else 'overloaded' if status >= 500 else None


def openai_ended(chat, event, model, paid, produced, unpaid=('usage_limit',)):
    """(counters, cost, limited, status) for the event that ends an OpenAI stream, None for any other. `limited`: what to
    say when a usage limit ended it before any output, after a 200 (2026-11-23); `unpaid`: the plan's codes for that."""
    kind, final = event.get('type'), event.get('response') or {}
    error = (event.get('error') or event) if paid and kind == 'error' else final.get('error')
    code = str(error.get('code') if isinstance(error, dict) and kind in ('error', 'response.failed', 'response.incomplete') else '')
    used_up = any(part in code for part in OPENAI_LIMITS)
    if paid and (used_up or kind == 'response.completed'):  # Whatever came out before it: the key's limit is news.
        chat.openai_refused = {'reason': 'limit', 'at': time.time()} if used_up else None
    limited = not produced and any(part in code for part in ((*OPENAI_LIMITS, 'rate_limit') if paid else unpaid))
    if not limited and kind not in ('response.completed', 'response.failed', 'response.incomplete'):
        return None
    counters, details = usage(final), (final.get('usage') or {}).get('input_tokens_details') or {}
    tokens, output, cached = (counters[key] for key in ('input_tokens', 'output_tokens', 'cached_input_tokens'))
    read, written = cached or 0, details.get('cache_write_tokens') or 0  # Both are counted in tokens.
    cost = cost_micros(model, max(tokens-read-written, 0), output, read, written) if paid and None not in (tokens, output) else None
    return counters, cost, RATE_LIMITED if limited else '', 'failed' if kind == 'error' else kind.split('.')[1]


async def events(lines):
    """SSE data records can span lines. Do not treat a text delta as successful completion."""
    data = []
    async for line in lines:
        if line.startswith('data:'):
            data.append(line[5:].lstrip())
        elif not line and data:
            text = '\n'.join(data)
            data = []
            if text != '[DONE]':
                yield json.loads(text)
    if data and '\n'.join(data) != '[DONE]':
        yield json.loads('\n'.join(data))


class Refused(ValueError):
    """parse_reply's own refusal, its message a fixed reason that never quotes the output (ChatResult.detail)."""


def invalid(result, exc):
    """The output was unreadable: nothing is kept, and the detail is a fixed reason that never quotes it."""
    result.status = 'invalid_output'
    result.error = UNREADABLE
    # Only the parsers' own fixed reasons; any other error (JSON, pydantic, a URL's port) may quote the output.
    result.detail = str(exc) if type(exc) is Refused else type(exc).__name__
    LOG.info('Model output refused: %s', result.detail)
    note('reply', result.detail, exc)
    return result


def parse_reply(result, output, context):
    """Check and render a completed model's JSON reply into result, whichever model wrote it."""
    try:
        parsed = json.loads(output)
        reply, draft = parsed['reply'], parsed['request_draft']
        response_kind, reaction = parsed.get('response_kind', 'reply'), parsed.get('reaction')
        if (not isinstance(reply, str) or
                (draft is not None and (not isinstance(draft, str) or not 5 <= len(draft) <= 4000))):
            raise Refused('Invalid reply shape')
        notes = parsed.get('notes', [])
        if not isinstance(notes, list) or len(notes) > 3:
            raise Refused('Invalid notes')
        validate_response(response_kind, reply, reaction, draft=draft, notes=notes)
        allow_closing = parsed.get('allow_closing', False)
        if type(allow_closing) is not bool:
            raise Refused('Only a completed text exchange can allow a shortcut')
        # The flag only unlocks a shortcut: a contradictory one is void, the reply stands.
        allow_closing = allow_closing and response_kind == 'reply' and not draft
        if context.get('force_text_reply') and response_kind != 'reply':
            from .fri_mentions import force_text
            fallback = force_text(ChatResult(status='completed', response_kind=response_kind, reaction=reaction))
            response_kind, reply, reaction = fallback.response_kind, fallback.reply, None
            allow_closing = False
        if response_kind != 'reply' and not acknowledgment_allowed(context):
            raise Refused('This turn needs a text response or action')
        # Every path's words pass here before delivery and saving: the reply, and what a draft would save later.
        if response_kind == 'reply':
            full = link_posts(render_times(reply, said_at(context)), context)
            if not (reply := shorten(full)):
                raise Refused('Invalid reply shape')
            if reply != full:
                LOG.info('Model reply shortened: %d to %d', units(full), units(reply))
        draft, rendered_draft = render_tree(draft, said_at(context))
        if not rendered_draft:
            reply, draft, response_kind = TIME_ASK, None, 'reply'
        elif draft is not None:
            # Its body is shown in the preview and submitted as Fri's words (fri #204). A kept
            # link gains <…> and a dropped one shortens it: it must still fit, or the reply is
            # unreadable.
            draft = link_posts(draft, context, empty='')
            if not submittable(draft):
                raise Refused('Invalid draft once its links are checked')
        result.reply, result.draft, result.notes, result.action = reply, draft, notes, None
        result.response_kind, result.reaction = response_kind, reaction
        result.allow_closing = allow_closing
    except (ValueError, KeyError, TypeError) as exc:
        invalid(result, exc)
    return result


def parse_tool_call(result, name, args, call_id, context):
    """Check and render the model's one native tool call into result.action, whichever model made it. `args` may be
    the raw JSON a provider streamed. The reply stays empty: the tool's receipt comes back for the next step."""
    try:
        if isinstance(args, str):
            args = json.loads(args)
        spec, offered = TOOLS.get(name), context.get('actions', {})
        if offered and name not in offered and name in tool_names(context)[0]:  # Withdrawn since: the runner refuses it as a step.
            result.action, result.tool_call_id, result.status, result.error = {'kind': name}, call_id, 'completed', ''
            return result
        if spec is None or name not in offered:
            raise Refused('Invalid or unavailable action')
        try:
            action = {'kind': name, **validate_args(spec, args, context)}
        except (ValueError, KeyError, TypeError):
            raise Refused('Invalid or unavailable action') from None
        # What the call would post or save later (a clarifying question) passes here as a reply's words do.
        action, rendered = render_tree(action, said_at(context), prose(action))
        if not rendered:
            result.reply, action = TIME_ASK, None
        elif name == 'clarify':
            # Its question goes out and is saved as a reply would; the topic stays an exact excerpt.
            question = link_posts(action['question'], context, empty='')
            if len(question.strip()) < 3:  # Only a dropped link: no question left to hold.
                result.reply, action = LINK_EMPTY, None
            else:
                from .state.fri_pending import Clarification
                action = {**action, 'question': question}
                # A kept link gains <…>: the question must still fit, or the reply is unreadable.
                Clarification.model_validate({k: v for k, v in action.items() if k != 'kind'})
        result.action, result.tool_call_id = action, call_id
        result.status, result.error = 'completed', ''
    except (ValueError, KeyError, TypeError) as exc:
        invalid(result, exc)
    return result


def read_key(path):
    """An API key, read only when needed and never logged; None without a non-empty key file."""
    try:
        with open(path, encoding='utf-8') as file:
            return file.read().strip() or None
    except (OSError, UnicodeDecodeError):
        return None


def claude_key():
    return read_key(os.environ.get('FRI_ANTHROPIC_KEY_FILE', '/auth/anthropic-key'))


def openai_key():
    """None too for anything but one printable ASCII word: httpx's error for an illegal header value quotes it."""
    key = read_key(os.environ.get('FRI_OPENAI_KEY_FILE', ''))
    return key if key and re.fullmatch('[!-~]+', key) else None


DRAFT_NOTE = 'null, or a self-contained request of 5 to 4000 characters.'


def claude_reply_schema(schema):
    """The reply schema as Claude's structured outputs take it. Its schema carries no length limits (claude_clean), so
    the draft's bounds are said in words (fri #422)."""
    draft = {**schema['properties']['request_draft'], 'description': DRAFT_NOTE}
    return claude_clean({**schema, 'properties': {**schema['properties'], 'request_draft': draft}})


def tool_names(context):
    """The tools a request carries and how the model may use them. The turn's first tools and every one called since
    (the APIs require it) stay, so the tools, system text and history ahead of the turn's own steps are the cache's
    bytes again. available_actions names those still offered; with none left, all are barred from use."""
    offered, trace = set(context.get('actions') or ()) & set(TOOLS), context.get('tool_trace') or ()
    kept = {*(context.get('initial_tools') or ()), *(step['name'] for step in trace)} & set(TOOLS)
    if offered:
        return offered | kept, 'auto'
    return (kept, 'none') if trace and kept else (set(), None)


def tool_id(step, index):
    """A step's tool call id as Claude takes it (letters, digits, _ and -), the same in the call and its result."""
    return re.sub(r'[^A-Za-z0-9_-]', '_', str(step.get('call_id') or '')) or f'toolu_{index}'


def claude_content(content):
    """A Responses API message's content as Claude content blocks: text, and images as base64 data only. Anthropic never
    fetches a URL for Fri: an image that isn't inline data refuses the request (ValueError) before it is sent."""
    if isinstance(content, str):
        return content
    blocks = []
    for part in content:
        if part['type'] == 'input_text':
            blocks.append({'type': 'text', 'text': part['text']})
        elif part['image_url'].startswith('data:'):
            head, data = part['image_url'].split(',', 1)
            blocks.append({'type': 'image', 'source': {'type': 'base64', 'media_type': head[5:].split(';')[0],
                                                       'data': data}})
        else:
            raise ValueError('An image that is not inline data')
    return blocks


def wire_content(part):
    """A part's Responses API content: its text, and images after it as input_image blocks."""
    if not part.images:
        return part.content
    return [{'type': 'input_text', 'text': part.content}] + [
        {'type': 'input_image', 'image_url': value, 'detail': 'auto'} for value in part.images]


def claude_request(payload, context, model, effort):
    """The plan request as a Messages request, laid out for the prompt cache: the tools, the constant INSTRUCTIONS as
    system block 1 (breakpoint 1), the turn's variable rules in block 2, then history with breakpoint 2 on the last
    saved turn's assistant message, and the final user message (context and images) uncached, with the rule for any
    lessons in a system message right after it. The turn's tool calls follow, each a tool_use and its tool_result."""
    parts = assemble(payload.turn, provider='claude')
    messages = []
    for part in parts:
        if part.role is not Role.system:
            content = claude_content(wire_content(part))
            if part.cache:
                content = [{'type': 'text', 'text': content, 'cache_control': {'type': 'ephemeral'}}]
            messages.append({'role': 'system' if part.role is Role.developer else part.role.value, 'content': content})
    for index, step in enumerate(context.get('tool_trace') or ()):
        identifier = tool_id(step, index)
        messages.append({'role': 'assistant', 'content': [
            {'type': 'tool_use', 'id': identifier, 'name': step['name'], 'input': step['args']}]})
        result = [{'type': 'text', 'text': model_json({'receipt': step['receipt'],
                                                       'available_actions': step['remaining_actions']})}]
        result += claude_content([{'type': 'input_image', 'image_url': image} for image in step['new_images']])
        messages.append({'role': 'user', 'content': [{'type': 'tool_result', 'tool_use_id': identifier, 'content': result}]})
    system = [part for part in parts if part.role is Role.system]
    request = {'model': model, 'max_tokens': 16000, 'messages': messages,
               'system': [{'type': 'text', 'text': system[0].content, 'cache_control': {'type': 'ephemeral'}},
                          {'type': 'text', 'text': ''.join(part.content for part in system[1:])}],
               'output_config': {'effort': effort, 'format': {'type': 'json_schema', 'schema': claude_reply_schema(
                   payload['text']['format']['schema'])}}}
    names, choice = tool_names(context)
    if choice:
        request['tools'] = claude_tools(names)
        request['tool_choice'] = {'type': 'none'} if choice == 'none' else {'type': 'auto', 'disable_parallel_tool_use': True}
    if 'haiku' not in model:  # A refusal is retried on the model the API picks for it; Haiku has no such fallback.
        request.update(betas=['server-side-fallback-2026-07-01'], fallbacks='default')
        if any(message['role'] == 'system' for message in messages):
            request['fallbacks'] = [{'model': name} for name in LESSON_FALLBACKS.get(model, ())]
            if not request['fallbacks']:
                del request['fallbacks']
    return request


def claude_failover(anthropic, exc):
    """The Failover reason for a Claude error raised before any output, or None when the plan would fail alike."""
    if isinstance(exc, (anthropic.AuthenticationError, anthropic.PermissionDeniedError)):
        return 'auth'
    if isinstance(exc, anthropic.APIStatusError) and (
            exc.status_code == 402 or getattr(exc, 'type', None) == 'billing_error'
            or 'spend_limit' in str(getattr(exc, 'error_code', None) or '')
            or re.search(r'credit balance|spend(ing)? limit', str(exc), re.I)):
        return 'billing'  # The account's credit or spending limit: nothing on Claude works until it's raised.
    if isinstance(exc, anthropic.RateLimitError):
        return 'rate_limited'
    if isinstance(exc, anthropic.APIStatusError) and exc.status_code >= 500:
        return 'overloaded'
    if isinstance(exc, (anthropic.APIConnectionError, TimeoutError)):
        return 'connection'
    return None


async def claude_sdk(chat):
    if (latch := chat.latched()):
        raise Failover(latch['reason'])
    key = claude_key()
    if key is None:  # Like a refused key: skipped a while, and the owner hears why (see Fri.owner_reviews).
        chat.claude_off = (time.monotonic() + CLAUDE_LATCH, 'auth', time.time())
        raise Failover('auth')
    try:  # Only when it's needed (the SDK costs memory), and off the event loop: the first import takes ~0.4 s.
        # Never straight from sys.modules: one a start is still loading is there half done, and this waits for it.
        sdk = await asyncio.to_thread(importlib.import_module, 'anthropic')
    except Exception:
        raise Failover('connection') from None
    return sdk, key


def claude_failed(chat, sdk, exc, opened):
    reason = None if opened else claude_failover(sdk, exc)
    if reason in ('auth', 'billing'):
        chat.claude_off = (time.monotonic() + CLAUDE_LATCH, reason, time.time())
    return reason


def claude_usage(message, model):
    """A message's counters, and its cost at `model`'s price."""
    data = message.usage
    cached, created = data.cache_read_input_tokens or 0, data.cache_creation_input_tokens or 0
    return {'input_tokens': data.input_tokens + cached + created, 'output_tokens': data.output_tokens,
            'cached_input_tokens': cached, 'reasoning_output_tokens': None}, cost_micros(
        model, data.input_tokens, data.output_tokens, cached, created)


def legacy_turn(text, context):
    """shortcut: today's plain dicts handed to persona.assemble as one LegacyTurn, the only caller-facing shape until
    a typed turn context builds the user message. `text` is the cleaned current message."""
    memory, tool_trace = context.get('personal_memory', {'enabled': False, 'notes': []}), context.get('tool_trace')
    data = {
        # Facts are data in a user message, never inserted into developer instructions.
        'approved_server_facts_for_reference': context['facts'],
        'personal_memory': {**memory, 'notes': [{k: v for k, v in note.items() if k != 'provenance'}
                                                for note in memory.get('notes', [])]},
        **({'your_summary_of_speaker_untrusted': context['member_summary']['text']}
           if context.get('member_summary') else {}),
        **{key: [{k: row[k] for k in ('kind', 'topic', 'body')} for row in context[name]]
           for key, name in (('server_lore_untrusted', 'server_lore'), ('fri_self_model', 'self_model')) if context.get(name)},
        **({'lessons_from_reactions': [row['body'] for row in context['lessons']]} if context.get('lessons') else {}),
        'recent_channel_context': [recent_view(row) for row in context.get('recent', [])],
        'message_burst': [posted_view(row) for row in context.get('message_burst', [])],
        'reply_target': [posted_view(carded(row, context.get('target_cards'), context.get('target_reactions'))) for row in context.get('reply_target', [])],
        'invited_channel_context': context.get('invited_context', []),
        'inspected_image_source': context.get('image_provenance'),
        'inspected_images': context.get('inspected_images', []),
        **({'own_media_not_inspected': context['own_media_not_inspected']}
           if context.get('own_media_not_inspected') else {}),
        'channel_summary_untrusted': context.get('summary', ''),
        'speaker_history_untrusted': context.get('historical_topics', []),
        'with_you_elsewhere_untrusted': [{'channel': row['channel'], 'minutes_ago': row['minutes_ago'],
                                          'message': row['input'][:300]} for row in context.get('elsewhere', [])],
        'meme_attention': context.get('meme_attention', {}),
        # The tool list carries each tool's standing description: only a different one is said here.
        'available_actions': {name: {k: v for k, v in offer.items() if k != 'description' or name not in TOOLS
                                     or v != TOOLS[name].description}
                              for name, offer in context.get('initial_actions', context.get('actions', {})).items()},
        'response_options': {'quiet': acknowledgment_allowed(context),
                             'reactions': list(REACTIONS) if acknowledgment_allowed(context) else []},
        'pending_request': context.get('pending'),
        **({'unaddressed_followup': True} if context.get('unaddressed_followup') else {}),
        'requests_enabled': context.get('requests_enabled', True),
        'requester_is_owner': context.get('requester_is_owner', False),
        'recent_gene_receipts_untrusted': context.get('gene_receipts', []),
        'your_gene_requests': None if context.get('requests') is None else
            [request_view(row) for row in context['requests']],
        'your_open_loops': None if context.get('loops') is None else loops_view(context['loops'], context.get('source')),
        # A turn's tool results ride in tool_trace (the first message stays byte for byte); only a replay's carry here.
        'action_result_untrusted': None if tool_trace else context.get('action_result'),
        'action_results_untrusted': [] if tool_trace else context.get('action_results', []),
        'recent_web_research_untrusted': context.get('web_research', []),
        **({'message_link_cards': context['message_link_cards']} if context.get('message_link_cards') else {}),
        'speaker': context.get('speaker', {}), 'source': context.get('source'),
        'speaker_display_name': context.get('display_name', ''), 'message': text}
    # What the turn's tools looked at rides in their results, after the turn's own message (see claude_request).
    looked = sum(len(step['new_images']) for step in tool_trace or ())
    if looked:
        context = {**context, 'images': list(context.get('images') or ())[:-looked]}
    return LegacyTurn(context, data, shows_links(context), model_json)  # fri_eval.ascii_baseline swaps it


def wire_step(step, index):
    """One of the turn's tool calls as Responses input: the call, its result, and what the tool looked at."""
    identifier = step.get('call_id') or f'call_{index}'
    items = [{'type': 'function_call', 'call_id': identifier, 'name': step['name'], 'arguments': json.dumps(step['args'])},
             {'type': 'function_call_output', 'call_id': identifier,
              'output': model_json({'receipt': step['receipt'], 'available_actions': step['remaining_actions']})}]
    if step['new_images']:
        items.append({'role': 'user', 'content': [{'type': 'input_text', 'text': 'What that tool looked at:'}] + [
            {'type': 'input_image', 'image_url': image, 'detail': 'auto'} for image in step['new_images']]})
    return items


class Payload(dict):
    """The plan's request body, with the turn it was built from, so claude_request lays out the same turn."""

    turn: LegacyTurn


class Chat:
    def __init__(self, subscription, transport=None):
        self.subscription, self.transport = subscription, transport
        self.cache_off = 0.0  # Monotonic time the plan's prompt_cache_key hint is sent again after a failure.
        self.claude_off = None  # (monotonic until, reason, since): Claude skipped after a billing or auth failover.
        self.openai_refused = None  # {'reason': 'auth' or 'limit', 'at': time}: the API key's last refusal, for the owner.
        self.force_provider = None  # Evals only (fri_eval --provider): that provider alone answers, no failover.
        self.claude_chat_model = ''  # Evals only: the controller's Claude reply model, which contexts there lack.
        self.claude_spend_guard, self.model_provider = False, None  # Evals get these from status, not /chat/context.

    def latched(self):
        """Why Claude is skipped right now, and until when (wall clock), or None."""
        if self.claude_off and time.monotonic() < self.claude_off[0]:
            return {'reason': self.claude_off[1], 'since': self.claude_off[2],
                    'until': time.time() + self.claude_off[0] - time.monotonic()}
        return None

    async def headers(self):
        """An OpenAI call's sign-in: the API key when one is set up, and then never the plan."""
        if not keyed():
            return await self.plan_headers()
        if (key := openai_key()) is None:
            self.openai_refused = {'reason': 'auth', 'at': time.time()}
            raise SubscriptionError(RATE_LIMITED)
        return {'Authorization': 'Bearer ' + key}

    async def plan_headers(self):
        token = await asyncio.to_thread(self.subscription.access_token)
        return {'Authorization': 'Bearer ' + token}

    async def models(self):
        if keyed():
            return sorted({*TIERS, *(model for model, _ in BACKUPS.values())})
        async with httpx.AsyncClient(timeout=30, trust_env=False, transport=self.transport) as client:
            response = await client.get(RESOURCE + '/models', headers=await self.headers())
            if response.status_code != 200:
                raise SubscriptionError('The subscription model list could not be refreshed. Try reconnecting Fri.')
            return sorted({m['slug'] for m in response.json()['models'] if m.get('visibility') == 'list'})

    async def respond(self, text, context, *, ready=None):
        """ready: the caller's last checks, run once signed in so nothing waits between them and the request. They run
        again, in full, before a second provider's request and before Claude's flat retry (fri #424 round 1): what was
        taken back meanwhile never reaches it, and a refusal there sends nothing. The turn's fence may add
        `record(provider, model, effort, result, failover)`, told of each attempt that sent something as it ends.

        Each request is built after them, from the context they leave.
        """
        began = time.monotonic()

        def spend_guarded():
            return self.claude_spend_guard or context.get('claude_spend_guard') is True

        async def attempt(provider, model, effort):
            async def cleared():
                if ready:
                    await ready()
                if provider == 'claude' and spend_guarded():
                    raise Failover('spend_guard')
                return self.payload(text, context)

            if provider == 'claude':
                if spend_guarded():
                    raise Failover('spend_guard')
                return await self.claude(context, model, effort, cleared)
            return await self.plan(context, model, effort, cleared)

        config = {'claude_chat_model': self.claude_chat_model, 'model_provider': self.model_provider, **context,
                  'claude_spend_guard': spend_guarded()}
        order = route(config, context['model'], context['effort'])
        provider = self.force_provider
        if provider:
            order = [choice for choice in order if choice[0] == provider]
        fence = context.get('fence') or {}
        result = await call(order, attempt, fence.get('record'))
        if result is None:  # Nothing was sent: Claude alone was asked, and it's unavailable.
            result = ChatResult(status='failed', error=RATE_LIMITED)
        result.elapsed_ms = round((time.monotonic()-began)*1000)
        return result

    def payload(self, text, context):
        """The plan's request for this turn; Claude's is laid out from it (claude_request)."""
        turn = legacy_turn(clean(text, 4000), context)
        parts = assemble(turn, provider='chatgpt')
        schema = REPLY_SCHEMA
        if context.get('force_text_reply'):
            schema = {**REPLY_SCHEMA, 'properties': {**REPLY_SCHEMA['properties'],
                'response_kind': {'type': 'string', 'enum': ['reply']},
                'reaction': {'type': 'null'}}}
        payload = Payload({'model': context['model'], 'reasoning': {'effort': context['effort']},
                           'store': False, 'stream': True,
                           'instructions': ''.join(p.content for p in parts if p.role is Role.system),
                           'input': [{'role': p.role.value, 'content': wire_content(p)}
                                     for p in parts if p.role is not Role.system] + [
                               item for index, step in enumerate(context.get('tool_trace') or ())
                               for item in wire_step(step, index)],
                           'text': {'format': {'type': 'json_schema', 'name': 'fri_reply',
                                               'strict': True, 'schema': schema}}})
        payload.turn = turn
        names, choice = tool_names(context)
        if choice:
            payload.update(tools=openai_tools(names), tool_choice=choice, parallel_tool_calls=False)
        key = cache_key(context.get('source'))
        if key and time.monotonic() >= self.cache_off:
            payload['prompt_cache_key'] = key
        return payload

    async def plan(self, context, model, effort, cleared):
        """One request to OpenAI, on the plan or the API key. Failover when it answered nothing it could: a rate or usage
        limit, sign-in, a server error, or a connection lost before any response."""
        result, paid = ChatResult(provider='chatgpt', model=model, effort=effort), keyed()
        try:
            headers = await self.headers()
        except SubscriptionError as exc:
            result.error, result.status = str(exc), 'failed'
            raise Failover('auth', result) from None
        payload = await cleared()
        payload.update(model=model, reasoning={'effort': effort})
        text_parts, calls = {}, {}  # Streamed text and tool calls by output index, for a terminal event without output.
        answered, produced, exempt, refused = False, False, False, False
        began = time.monotonic()
        try:
            async with asyncio.timeout(MODEL_DEADLINE), httpx.AsyncClient(
                    timeout=httpx.Timeout(300, connect=30), trust_env=False,
                    transport=self.transport, follow_redirects=False) as client:
                async with client.stream('POST', RESOURCE + '/responses', json=payload, headers=headers) as response:
                    answered = True
                    if response.status_code != 200:
                        exempt = response.status_code in (401, 403, 429)
                        result.status = 'failed'
                        reason = await openai_failover(self, response, paid)
                        result.error = 'big ai didn’t take that request. the owner can check my subscription connection and model setting.'
                        if reason:
                            if paid or reason == 'rate_limited':
                                result.error = CUT_OFF if reason == 'overloaded' else RATE_LIMITED
                            raise Failover(reason, result)
                        return result
                    async for event in events(response.aiter_lines()):
                        kind = event.get('type')
                        part = event.get('part')
                        refused = (refused or str(kind or '').startswith('response.refusal.')
                                   or (kind == 'response.content_part.added' and isinstance(part, dict)
                                       and part.get('type') == 'refusal'))
                        # Only real output counts: output and reasoning events, or a terminal response carrying
                        # output. Status, error and unknown events don't, so they still drop the hint below.
                        produced = produced or str(kind or '').startswith(OUTPUT_EVENTS) or bool(
                            (event.get('response') or {}).get('output'))
                        if produced and result.llm_ttft_ms is None:
                            result.llm_ttft_ms = (time.monotonic()-began)*1000
                        key = (event.get('output_index', 0), event.get('content_index', 0))
                        if kind == 'response.output_text.delta':
                            text_parts[key] = text_parts.get(key, '') + event.get('delta', '')
                        elif kind == 'response.output_text.done':
                            text_parts[key] = event.get('text', text_parts.get(key, ''))
                        elif kind in ('response.output_item.added', 'response.output_item.done') and (
                                (event.get('item') or {}).get('type') == 'function_call'):
                            call = calls.setdefault(key[0], {})
                            call.update({k: v for k, v in event['item'].items() if k in ('call_id', 'name', 'arguments') and v})
                        elif kind == 'response.function_call_arguments.delta':
                            call = calls.setdefault(key[0], {})
                            call['arguments'] = call.get('arguments', '') + (event.get('delta') or '')
                        elif kind == 'response.function_call_arguments.done':
                            calls.setdefault(key[0], {})['arguments'] = event.get('arguments', calls.get(key[0], {}).get('arguments', ''))
                        if (ended := openai_ended(self, event, model, paid, produced)) is None:
                            continue
                        result.counters, result.cost_micros, limited, result.status = ended
                        if limited:
                            result.error, exempt = limited, True
                            raise Failover('usage_limit', result)
                        final = event.get('response') or {}
                        if refused or any(part.get('type') == 'refusal' for item in final.get('output', [])
                                          if item.get('type') == 'message' for part in item.get('content', [])):
                            result.status, result.error, result.failover = 'failed', REFUSED, 'refusal'
                            return result
                        if result.status != 'completed':
                            result.error = 'big ai didn’t finish that reply. check usage or try again in a bit.'
                            return result
                        items = [item for item in final.get('output', []) if item.get('type') == 'function_call'] or [
                            calls[index] for index in sorted(calls)]
                        if items:
                            if len(items) != 1:
                                return invalid(result, Refused('More than one tool call'))
                            return parse_tool_call(result, items[0].get('name'), items[0].get('arguments', ''),
                                                   items[0].get('call_id'), context)
                        output = ''.join(part.get('text', '') for item in final.get('output', [])
                                         if item.get('type') == 'message' for part in item.get('content', [])
                                         if part.get('type') == 'output_text')
                        # Plan streaming may omit output items from the terminal event.
                        # Only use accumulated text once response.completed confirms success.
                        output = output or ''.join(text_parts[key] for key in sorted(text_parts))
                        return parse_reply(result, output, context)
        except (TimeoutError, httpx.HTTPError, ValueError, KeyError, TypeError) as exc:
            result.error = CUT_OFF
            if not answered and isinstance(exc, (TimeoutError, httpx.HTTPError)):  # Before any response at all.
                raise Failover('connection', result) from None
        finally:
            result.llm_total_ms = (time.monotonic()-began)*1000
            # The hint only saves tokens. If it breaks a request, the server answers and fails it before any
            # output, in whatever error format, so any such failure except auth and rate limits drops it for
            # an hour. The failed reply is never replayed; a needless drop costs tokens for that hour.
            if ('prompt_cache_key' in payload and answered and not produced and not exempt
                    and result.status != 'completed'):
                self.cache_off = time.monotonic() + CACHE_RETRY
        if refused:
            result.status, result.error, result.failover = 'failed', REFUSED, 'refusal'
            return result
        result.error = result.error or CUT_OFF
        return result

    async def claude(self, context, model, effort, cleared):
        """The same request on Claude's API. Failover on a limit, an outage, a lost connection before any output, or a
        key that's missing or refused; billing and auth (a missing key too) also skip Claude for CLAUDE_LATCH seconds."""
        anthropic, key = await claude_sdk(self)
        payload = await cleared()
        result = ChatResult(status='failed', error=FIZZLED, model=model, effort=effort, provider='claude')
        try:
            request = claude_request(payload, context, model, effort)
        except ValueError:
            result.error = IMAGE_LINK
            return result
        opened, finished = False, False
        began = time.monotonic()
        try:
            sdk_args = {'http_client': anthropic.DefaultAsyncHttpxClient(trust_env=False)}
            async with asyncio.timeout(MODEL_DEADLINE), anthropic.AsyncAnthropic(
                    api_key=key, max_retries=0, **sdk_args) as client:
                async with client.beta.messages.stream(**request) as stream:
                    opened = True
                    async for event in stream:
                        if event.type == 'content_block_start' and result.llm_ttft_ms is None:
                            result.llm_ttft_ms = (time.monotonic()-began)*1000
                        if event.type == 'message_stop':
                            finished = True
                    message = await stream.get_final_message()
                    result.llm_total_ms = (time.monotonic()-began)*1000
        except Exception as exc:  # Any failure (API, a dropped or malformed stream) is a failed reply, never a dead turn.
            reason = claude_failed(self, anthropic, exc, opened)
            LOG.info('Claude attempt: model=%s stop_reason=None cache_read=0 failover=%s', model, reason)
            if reason:
                result.error = RATE_LIMITED if reason in ('rate_limited', 'billing') else CUT_OFF
                raise Failover(reason, result) from None
            return result
        # shortcut: priced as the model asked for, even when the server's refusal fallback answered on another.
        result.counters, result.cost_micros = claude_usage(message, model)
        result.model = message.model or model
        LOG.info('Claude attempt: model=%s stop_reason=%s cache_read=%s failover=None', result.model,
                 message.stop_reason, result.counters['cached_input_tokens'])
        if not finished or message.stop_reason is None:
            result.error = CUT_OFF
            return result
        if message.stop_reason == 'refusal':  # A content decision, even after the server's fallback: never retried.
            result.error, result.failover = REFUSED, 'refusal'
            return result
        calls = [block for block in message.content if block.type == 'tool_use']
        if message.stop_reason not in ('end_turn', 'tool_use'):
            return result
        result.status, result.error = 'completed', ''
        if message.stop_reason == 'tool_use':  # Any words beside the call are not the reply.
            if len(calls) != 1:
                return invalid(result, Refused('Exactly one tool call at a time'))
            return parse_tool_call(result, calls[0].name, calls[0].input, calls[0].id, context)
        if calls:
            return invalid(result, Refused('A tool call without its stop'))
        return parse_reply(result, ''.join(block.text for block in message.content if block.type == 'text'), context)
