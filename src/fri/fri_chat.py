"""Conversation with bounded harness actions, on the ChatGPT plan (official OAuth) or Claude's API (see fri_provider)."""

import asyncio
import hashlib
import importlib
import json
import logging
import os
import re
import sys
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone

import httpx

from . import fri_provider
from .agent.tools.schema import action_fields, action_union, work_actions
from .fri_history_search import valid_action as valid_history_action
from .fri_image_request import MAX_REQUEST
from .fri_links import EMPTY as LINK_EMPTY
from .fri_links import link_posts
from .fri_memory import CATEGORIES
from .fri_provider import Failover, call, cost_micros, route
from .fri_responses import KINDS, REACTIONS, acknowledgment_allowed, validate_response
from .fri_times import ASK as TIME_ASK
from .fri_times import prose, render_tree, said_at
from .fri_times import render as render_times
from .kernel.budget import OverBudget, PermitInvalid
from .persona.assemble import LegacyTurn, Role, Step, assemble, plain
from .persona.core import INSTRUCTIONS, VOICE  # noqa: F401 (the old names stay importable)
from .persona.rules import BESIDE_RULE, CARDS_RULE, SUMMARY_RULE, UNSEEN_RULE  # noqa: F401 (likewise)
from .privacy import clean, model_json
from .subscription import RESOURCE, SubscriptionError
from .surface.tools.text import WINDOWS

# Allow the 30s connect and 300s read timeouts, but bound streams that keep sending forever.
MODEL_DEADLINE = 360
# Replies' Claude model on the tier map (the owner panel names it); fri_provider.route picks the one used.
CLAUDE_MODEL = 'claude-opus-5-5'
CLAUDE_LATCH = 15 * 60  # After a billing or auth failover, Claude is skipped this long rather than failing every call.
CACHE_RETRY = 3600  # After a failure the plan's cache hint may have caused, it's left off this long.
LOG = logging.getLogger(__name__)
# What members see when a reply fails. Each says nothing went out.
RATE_LIMITED = 'mint’s ai wallet is tapped out for now, plan or rate limit. check usage or try me again later.'
UNREADABLE = 'my reply came out garbled, so nothing got sent. try me again.'
CUT_OFF = 'lost the connection mid-reply, so nothing got sent. try me again.'
FIZZLED = 'that one fizzled on my end, nothing got sent. try again in a sec.'
IMAGE_LINK = 'couldn’t load that image on my end, so nothing got sent. attach it again.'
REFUSED = 'gonna pass on that one.'


SCHEMA = {'type': 'object', 'properties': {
          'response_kind': {'type': 'string', 'enum': list(KINDS)},
          'allow_closing': {'type': 'boolean'},
          'reaction': {'type': ['string', 'null'], 'enum': [None, *REACTIONS]},
          'reply': {'type': 'string'},
          'request_draft': {'type': ['string', 'null']},
          'action': {'anyOf': action_union()},
          'notes': {'type': 'array', 'items': {'type': 'object', 'properties': {
              'category': {'type': 'string', 'enum': list(CATEGORIES)}, 'evidence': {'type': 'string'}},
              'required': ['category', 'evidence'], 'additionalProperties': False}}},
          'required': ['response_kind', 'allow_closing', 'reaction', 'reply', 'request_draft', 'notes', 'action'], 'additionalProperties': False}


WORK_ACTIONS = work_actions()


def valid_work_action(action):
    fields = WORK_ACTIONS.get(action.get('kind'), {})
    return (bool(fields) and set(action) == {'kind', *fields} and
        (action.get('kind') != 'history_search' or valid_history_action(action)) and
        all(type(action[key]) is typ for key, typ in fields.items()) and
        all(len(value) <= 4000 for value in action.values() if isinstance(value, str)) and
        ('version' not in action or 0 <= action['version'] < 1000000) and
        ('channel_id' not in action or re.fullmatch(r'[0-9]{0,25}', action['channel_id'])) and
        ('work_id' not in action or re.fullmatch(r'(?:[a-f0-9]{32})?', action['work_id'])) and
        ('state' not in action or action['state'] in ('open', 'completed', 'cancelled')))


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
        [context.get(key) for key in ('invited_context', 'action_result', 'action_results', 'inspected_images')])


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
    panel is private too, so its empty reminder list becomes null: reminders never show there. A kind or row
    in an unexpected shape is dropped rather than breaking the reply.
    """
    def date(value):
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return None
        try:
            return datetime.fromtimestamp(value, timezone.utc).isoformat(timespec='seconds')
        except (OverflowError, OSError, ValueError):
            return None
    def rows(kind):
        value = loops.get(kind) if isinstance(loops, dict) else None
        return [row for row in value if isinstance(row, dict)] if isinstance(value, list) else None
    dm = (source or {}).get('kind') == 'discord_message' and (source or {}).get('guild_id') is None
    reminders, saved_work, game_nights = rows('reminders'), rows('saved_work'), rows('game_nights')
    return {'reminders': None if reminders is None or not dm else
                [{**row, 'text': str(row.get('text', ''))[:300], 'due': date(row.get('due'))} for row in reminders],
            'saved_work': None if saved_work is None else
                [{**row, 'updated': date(row.get('updated'))} for row in saved_work],
            'game_nights': None if game_nights is None else
                [{**row, 'options': [date(value) for value in row['options']] if isinstance(row.get('options'), list)
                  else None, 'chosen': date(row.get('chosen'))} for row in game_nights]}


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
    settings_preview: dict | None = None
    post_preview: dict | None = None
    social_preview: dict | None = None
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
    # The model and effort that actually answered, when not the configured ones (the Claude fallback).
    model: str | None = None
    effort: str | None = None
    provider: str | None = None  # 'chatgpt' or 'claude', whichever this attempt went to.
    cost_micros: int | None = None  # Claude's price of this attempt; unknown on the plan.
    failover: str | None = None  # 'refusal': Claude declined it, recorded with the attempt's usage.
    detail: str = ''  # Why parse_reply refused the model's output: a fixed reason, never its content.
    elapsed_ms: int | None = None  # How long respond took, for evals.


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


def parse_reply(result, output, context):
    """Check and render a completed model's JSON reply into result, whichever model wrote it."""
    try:
        parsed = json.loads(output)
        reply, draft = parsed['reply'], parsed['request_draft']
        action = parsed.get('action')
        response_kind, reaction = parsed.get('response_kind', 'reply'), parsed.get('reaction')
        if action is not None:
            web = isinstance(action, dict) and action.get('kind') in ('web_search', 'web_sources', 'web_refine', 'image_search')
            control = isinstance(action, dict) and action.get('kind') == 'gene_command'
            clarify = isinstance(action, dict) and action.get('kind') == 'clarify'
            voice = isinstance(action, dict) and action.get('kind') == 'preview_voice'
            image = isinstance(action, dict) and action.get('kind') == 'image_search'
            recent = isinstance(action, dict) and action.get('kind') == 'read_recent'
            parameter = 'voice_notes' if voice else ('query' if web else 'channel_id')
            work = isinstance(action, dict) and action.get('kind') in WORK_ACTIONS
            expected = {'kind', *WORK_ACTIONS[action['kind']]} if work else ({'kind', 'action', 'argument'} if control else {'kind', parameter})
            if recent:
                expected = {'kind', 'channel_id', 'window'}
            if clarify:
                from .fri_pending import Clarification
                Clarification.model_validate({k: v for k, v in action.items() if k != 'kind'})
                expected = {'kind', 'goal', 'question', 'topic'}
                if action['goal'] not in context.get('actions', {}).get('clarify', {}).get('goals', []):
                    raise Refused('Unavailable clarification')
            if control:
                from .gene_controls import arguments
                arguments(action.get('action'), action.get('argument'))
            if (not isinstance(action, dict) or set(action) != expected or
                    action['kind'] not in context.get('actions', {}) or
                    (work and not valid_work_action(action)) or
                    (recent and action['window'] not in WINDOWS) or
                    (not clarify and not control and not work and (not isinstance(action[parameter], str) or len(action[parameter]) > (1500 if voice else MAX_REQUEST if image else 240 if web else 25)))):
                raise Refused('Invalid or unavailable action')
            if reply or draft is not None or parsed.get('notes', []):
                raise Refused('An action with a reply, draft or notes')
        if (not isinstance(reply, str) or len(reply) > 1800 or
                (draft is not None and (not isinstance(draft, str) or not 5 <= len(draft) <= 4000))):
            raise Refused('Invalid reply shape')
        notes = parsed.get('notes', [])
        if not isinstance(notes, list) or len(notes) > 3:
            raise Refused('Invalid notes')
        validate_response(response_kind, reply, reaction, draft=draft, notes=notes, action=action)
        allow_closing = parsed.get('allow_closing', False)
        if type(allow_closing) is not bool or (allow_closing and (response_kind != 'reply' or action or draft)):
            raise Refused('Only a completed text exchange can allow a shortcut')
        if context.get('force_text_reply') and response_kind != 'reply':
            from .fri_mentions import force_text
            fallback = force_text(ChatResult(status='completed', response_kind=response_kind, reaction=reaction))
            response_kind, reply, reaction = fallback.response_kind, fallback.reply, None
            allow_closing = False
        if response_kind != 'reply' and not acknowledgment_allowed(context):
            raise Refused('This turn needs a text response or action')
        # Every path's words pass here before delivery and saving: the reply, and what an
        # action or draft would post or save later (a clarifying question, a draft's body).
        if response_kind == 'reply':
            reply = link_posts(render_times(reply, said_at(context)), context)
        action, rendered_action = render_tree(action, said_at(context), prose(action))
        draft, rendered_draft = render_tree(draft, said_at(context))
        if not (rendered_action and rendered_draft):
            reply, draft, action, response_kind = TIME_ASK, None, None, 'reply'
        elif draft is not None:
            # Its body is shown in the preview and submitted as Fri's words (fri #204). A kept
            # link gains <…> and a dropped one shortens it: it must still fit, or the reply is
            # unreadable.
            draft = link_posts(draft, context, empty='')
            if not submittable(draft):
                raise Refused('Invalid draft once its links are checked')
        elif isinstance(action, dict) and action.get('kind') == 'clarify':
            # Its question goes out and is saved as a reply would; the topic stays an exact excerpt.
            question = link_posts(action['question'], context, empty='')
            if len(question.strip()) < 3:  # Only a dropped link: no question left to hold.
                reply, action, response_kind = LINK_EMPTY, None, 'reply'
            else:
                action = {**action, 'question': question}
                # A kept link gains <…>: the question must still fit, or the reply is unreadable.
                from .fri_pending import Clarification
                Clarification.model_validate({k: v for k, v in action.items() if k != 'kind'})
        result.reply, result.draft, result.notes, result.action = reply, draft, notes, action
        result.response_kind, result.reaction = response_kind, reaction
        result.allow_closing = allow_closing
    except (ValueError, KeyError, TypeError) as exc:
        result.status = 'invalid_output'
        result.error = UNREADABLE
        # Only parse_reply's own fixed reasons; any other error (JSON, pydantic, a URL's port) may quote the output.
        result.detail = str(exc) if type(exc) is Refused else type(exc).__name__
        LOG.info('Model output refused: %s', result.detail)
    return result


def claude_key():
    """The Claude API key, read only when needed and never logged; None without a non-empty key file."""
    try:
        with open(os.environ.get('FRI_ANTHROPIC_KEY_FILE', '/auth/anthropic-key'), encoding='utf-8') as file:
            return file.read().strip() or None
    except (OSError, UnicodeDecodeError):
        return None


def claude_schema(schema, offered, flat=False):
    """The reply schema as Claude's structured outputs take it. Every action's grammar together is too large there, so
    only the actions offered this turn are listed; parse_reply refuses any other anyway.

    flat: for a turn offering so many that even those are too large (an owner's turn offers about 20), one action object
    instead, with kind and every field the offered kinds use, all required. Nullable or optional fields break the API's
    union and complexity limits there. flat_action then keeps only the chosen kind's own fields. Its first kind, "none",
    is no action: with every field required, a plain reply or a draft needs a way to say so (fri #422)."""
    null, *branches = schema['properties']['action']['anyOf']
    branches = [{**branch, 'properties': {**branch['properties'], 'kind': {**branch['properties']['kind'], 'enum': kinds}}}
                for branch in branches if (kinds := [k for k in branch['properties']['kind']['enum'] if k in offered])]
    if flat and branches:
        fields = {key: value for branch in branches for key, value in branch['properties'].items() if key != 'kind'}
        branches = [{'type': 'object', 'description': FLAT_NOTE, 'additionalProperties': False,
                     'properties': {'kind': {'type': 'string', 'enum': ['none', *(kind for branch in branches
                                                                                 for kind in branch['properties']['kind']['enum'])]},
                                    **fields}, 'required': ['kind', *fields]}]
    # Claude's schema carries no length limits (claude_clean), so the draft's bounds are said in words (fri #422).
    draft = {**schema['properties']['request_draft'], 'description': DRAFT_NOTE}
    return claude_clean({**schema, 'properties': {**schema['properties'], 'request_draft': draft,
                                                  'action': {'anyOf': [null, *branches]} if branches else null}})


FLAT_NOTE = ('Kind "none" is no action: choose it for a plain reply or a request_draft. Otherwise fill the fields your '
             'chosen kind uses. Every other field is ignored: give it an empty string, 0 or its first option.')
DRAFT_NOTE = 'null, or a self-contained request of 5 to 4000 characters; null whenever action is set.'
# Each action kind's own fields, the only ones a flat action keeps.
ACTION_FIELDS = action_fields()


def flat_action(output):
    """A flat-schema reply with its action cut to its kind's own fields, so parse_reply's exact key check still decides.
    An unknown kind keeps every field and fails there; output that isn't JSON is left for parse_reply to refuse."""
    try:
        parsed = json.loads(output)
        action = parsed['action']
        if isinstance(action, dict) and action.get('kind') == 'none':  # The flat schema's way to say no action.
            parsed['action'] = None
        elif isinstance(action, dict):
            parsed['action'] = {key: value for key, value in action.items()
                                if key in ACTION_FIELDS.get(action.get('kind'), action)}
        return json.dumps(parsed)
    except (ValueError, KeyError, TypeError):
        return output


def claude_clean(value):
    """No maxLength (parse_reply still checks lengths), and a nullable enum as anyOf, since null in an enum doesn't match
    a declared type list there. The same values are allowed."""
    if isinstance(value, dict) and isinstance(value.get('type'), list) and None in value.get('enum', ()):
        types = [kind for kind in value['type'] if kind != 'null']
        return {'anyOf': [{'type': 'null'}, claude_clean({**value, 'type': types[0] if len(types) == 1 else types,
                                                          'enum': [item for item in value['enum'] if item is not None]})]}
    if isinstance(value, dict):
        return {key: claude_clean(item) for key, item in value.items() if key != 'maxLength'}
    return [claude_clean(item) for item in value] if isinstance(value, list) else value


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
        return plain(part)
    return [{'type': 'input_text', 'text': plain(part)}] + [
        {'type': 'input_image', 'image_url': value, 'detail': 'auto'} for value in part.images]


def claude_request(payload, context, model, effort, flat=False, *, metered=False):
    """The plan request as a Messages request, laid out for the prompt cache: the constant INSTRUCTIONS as system block 1
    (breakpoint 1), the turn's variable rules in block 2, then history with breakpoint 2 on the last saved turn's
    assistant message, and the final user message (context and images) uncached."""
    parts = assemble(Step.single, payload.turn, provider='claude')
    messages = []
    for part in parts:
        if part.role is not Role.system:
            content = claude_content(wire_content(part))
            if part.cache:
                content = [{'type': 'text', 'text': content, 'cache_control': {'type': 'ephemeral'}}]
            messages.append({'role': part.role.value, 'content': content})
    system = [part for part in parts if part.role is Role.system]
    request = {'model': model, 'max_tokens': 16000, 'messages': messages,
               'system': [{'type': 'text', 'text': plain(system[0]), 'cache_control': {'type': 'ephemeral'}},
                          {'type': 'text', 'text': ''.join(map(plain, system[1:]))}],
               'output_config': {'effort': effort, 'format': {'type': 'json_schema', 'schema': claude_schema(
                   payload['text']['format']['schema'], context.get('actions', {}), flat)}}}
    if metered:
        request.update(inference_geo='global', service_tier='standard_only', speed='standard')
    elif 'haiku' not in model:  # A refusal is retried on the model the API picks for it; Haiku has no such fallback.
        request.update(betas=['server-side-fallback-2026-07-01'], fallbacks='default')
    return request


def cache_markers(value):
    if isinstance(value, list):
        for item in value:
            yield from cache_markers(item)
    elif isinstance(value, dict):
        for key, item in value.items():
            if key in ('cache_control', 'prompt_cache_breakpoint'):
                yield key, item
            else:
                yield from cache_markers(item)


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


def legacy_turn(text, context, revision=None):
    """shortcut: today's plain dicts handed to persona.assemble as one LegacyTurn, the only caller-facing shape until
    B's TurnContext (B-6) builds the user message as one Readable. `text` is the cleaned current message."""
    memory = context.get('personal_memory', {'enabled': False, 'notes': []})
    data = {
        # Facts are data in a user message, never inserted into developer instructions.
        'approved_server_facts_for_reference': context['facts'],
        'personal_memory': {**memory, 'notes': [{k: v for k, v in note.items() if k != 'provenance'}
                                                for note in memory.get('notes', [])]},
        **({'your_summary_of_speaker_untrusted': context['member_summary']['text']}
           if context.get('member_summary') else {}),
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
        'available_actions': context.get('actions', {}),
        'response_options': {'quiet': acknowledgment_allowed(context),
                             'reactions': list(REACTIONS) if acknowledgment_allowed(context) else []},
        'pending_request': context.get('pending'),
        'requests_enabled': context.get('requests_enabled', True),
        'requester_is_owner': context.get('requester_is_owner', False),
        'recent_gene_receipts_untrusted': context.get('gene_receipts', []),
        'your_gene_requests': None if context.get('requests') is None else
            [request_view(row) for row in context['requests']],
        'your_open_loops': None if context.get('loops') is None else loops_view(context['loops'], context.get('source')),
        'action_result_untrusted': context.get('action_result'),
        'action_results_untrusted': context.get('action_results', []),
        'recent_web_research_untrusted': context.get('web_research', []),
        **({'message_link_cards': context['message_link_cards']} if context.get('message_link_cards') else {}),
        'speaker': context.get('speaker', {}), 'source': context.get('source'),
        'speaker_display_name': context.get('display_name', ''), 'message': text}
    return LegacyTurn(context, data, shows_links(context), model_json, revision)  # fri_eval.ascii_baseline swaps it


class Payload(dict):
    """The plan's request body, with the turn it was built from, so claude_request lays out the same turn."""

    turn: LegacyTurn


class Chat:
    def __init__(self, subscription, transport=None, *, reply_budget=None, reply_keys=None):
        self.subscription, self.transport = subscription, transport
        self.reply_budget, self.reply_keys = reply_budget, reply_keys or {}
        self.cache_off = 0.0  # Monotonic time the plan's prompt_cache_key hint is sent again after a failure.
        self.claude_off = None  # (monotonic until, reason, since): Claude skipped after a billing or auth failover.
        self.force_provider = None  # Evals only (fri_eval --provider): that provider alone answers, no failover.
        self.claude_chat_model = ''  # Evals only: the controller's Claude reply model, which contexts there lack.
        self.claude_spend_guard = False  # Evals get this from status instead of /chat/context.
        self.lab_reply_budget = None  # Bound only to the isolated one-shot Lab Chat.

    @property
    def metered_reply(self):
        return self.reply_budget is not None and self.lab_reply_budget is None

    async def prepare_reply(self, provider, model, cleared, build, role='reply'):
        original_model = model
        while True:
            terms = fri_provider.request_ceiling({'provider': provider, 'model': model, 'role': role}, build=True)
            ceiling = fri_provider.request_ceiling(terms)
            if ceiling is None:
                raise PermitInvalid('unpriced reply terms')
            attempt = uuid.uuid4().hex
            cheaper = provider == 'claude' and model != 'claude-haiku-5-5'
            try:
                permit = await self.reply_budget.reserve(provider, attempt, ceiling)
            except OverBudget:
                if not cheaper:
                    raise Failover('billing') from None
            else:
                if not cheaper or permit.used_before_micros < 90_000_000:
                    break
                await permit.release_proven_unsent()
            model = 'claude-haiku-5-5'
        try:
            try:
                payload = await cleared(provider == 'claude' and role == 'reply' and model == original_model
                                        and permit.used_before_micros < 90_000_000)
            except Failover:
                raise PermitInvalid('reply readiness refused') from None
            body = build(payload, model)
            permit.authorize_send(fri_provider.request_ceiling(terms))
        except BaseException:
            await permit.release_proven_unsent()
            raise
        return body, attempt, terms

    async def settle_reply(self, attempt, terms, final, *, complete):
        if (cost := fri_provider.terminal_cost(terms, final, complete=complete)) is not None:
            await self.reply_budget.settle_verified(terms['provider'], attempt, cost, billed_month=None)

    def latched(self):
        """Why Claude is skipped right now, and until when (wall clock), or None."""
        if self.claude_off and time.monotonic() < self.claude_off[0]:
            return {'reason': self.claude_off[1], 'since': self.claude_off[2],
                    'until': time.time() + self.claude_off[0] - time.monotonic()}
        return None

    async def headers(self):
        if self.lab_reply_budget is not None:
            raise Failover('auth')
        token = await asyncio.to_thread(self.subscription.access_token)
        return {'Authorization': 'Bearer ' + token}

    async def models(self):
        async with httpx.AsyncClient(timeout=30, trust_env=False, transport=self.transport) as client:
            response = await client.get(RESOURCE + '/models', headers=await self.headers())
            if response.status_code != 200:
                raise SubscriptionError('The subscription model list could not be refreshed. Try reconnecting Fri.')
            return sorted({m['slug'] for m in response.json()['models'] if m.get('visibility') == 'list'})

    async def respond(self, text, context, *, ready=None, revision=None):
        """ready: the caller's last checks, run once signed in so nothing waits between them and the request. They run
        again, in full, before a second provider's request and before Claude's flat retry (fri #424 round 1): what was
        taken back meanwhile never reaches it, and a refusal there sends nothing. The turn's fence may add
        `record(provider, model, effort, result, failover)`, told of each attempt that sent something as it ends.

        Each request is built after them, from the context they leave.
        """
        began = time.monotonic()

        def spend_guarded():
            return not self.metered_reply and (self.claude_spend_guard or context.get('claude_spend_guard') is True)

        async def attempt(provider, model, effort):
            async def cleared(followup_metered=False):
                if ready:
                    await ready(followup_metered=True) if followup_metered and context.get('fence', {}).get('followup_eligible') else await ready()
                if provider == 'claude' and spend_guarded():
                    raise Failover('spend_guard')
                return self.payload(text, context, revision) if revision is not None else self.payload(text, context)

            if provider == 'claude':
                if spend_guarded():
                    raise Failover('spend_guard')
                return await self.claude(context, model, effort, cleared)
            return await self.plan(context, cleared)

        config = {'claude_chat_model': self.claude_chat_model, **context, 'claude_spend_guard': spend_guarded()}
        order = route(config, context['model'], context['effort'], metered=self.metered_reply)
        provider = None if self.metered_reply else 'claude' if self.lab_reply_budget is not None else self.force_provider
        if provider:
            order = [choice for choice in order if choice[0] == provider]
        fence = context.get('fence') or {}
        result, _ = await call(order, attempt, fence.get('record'))
        if result is None:  # Nothing was sent: Claude alone was asked, and it's unavailable.
            result = ChatResult(status='failed', error=RATE_LIMITED)
        result.elapsed_ms = round((time.monotonic()-began)*1000)
        return result

    def payload(self, text, context, revision=None):
        """The plan's request for this turn; Claude's is laid out from it (claude_request)."""
        turn = legacy_turn(clean(text, 4000), context, revision) if revision is not None else legacy_turn(clean(text, 4000), context)
        parts = assemble(Step.single, turn, provider='chatgpt')
        schema = SCHEMA
        if context.get('force_text_reply'):
            schema = {**SCHEMA, 'properties': {**SCHEMA['properties'],
                'response_kind': {'type': 'string', 'enum': ['reply']},
                'reaction': {'type': 'null'}}}
        payload = Payload({'model': context['model'], 'reasoning': {'effort': context['effort']},
                           'store': False, 'stream': True,
                           'instructions': ''.join(plain(p) for p in parts if p.role is Role.system),
                           'input': [{'role': p.role.value, 'content': wire_content(p)}
                                     for p in parts if p.role is not Role.system],
                           'text': {'format': {'type': 'json_schema', 'name': 'fri_reply',
                                               'strict': True, 'schema': schema}}})
        payload.turn = turn
        key = cache_key(context.get('source'))
        if key and time.monotonic() >= self.cache_off:
            payload['prompt_cache_key'] = key
        return payload

    async def plan(self, context, cleared):
        """One request on the ChatGPT plan. Failover when it answered nothing it could: a rate or usage limit, sign-in,
        a server error, or a connection lost before any response."""
        metered = self.metered_reply
        result = ChatResult(provider='openai' if metered else 'chatgpt')
        def build(payload, model):
            if (set(payload) - {'model', 'reasoning', 'store', 'stream', 'instructions', 'input', 'text', 'prompt_cache_key'}
                    or payload.get('model') != model or payload.get('store') is not False or payload.get('stream') is not True
                    or any(cache_markers(payload))):
                raise PermitInvalid('unpriced Responses body')
            return {**payload, 'service_tier': 'default', 'prompt_cache_options': {'ttl': '30m'},
                    'truncation': 'disabled', 'max_output_tokens': 128000}
        try:
            if metered:
                key = self.reply_keys.get('openai')
                if not isinstance(key, str) or not key.strip():
                    raise Failover('auth')
                headers = {'Authorization': 'Bearer ' + key}
            else:
                headers = await self.headers()
        except SubscriptionError as exc:
            result.error, result.status = str(exc), 'failed'
            raise Failover('auth', result) from None
        payload = {} if metered else await cleared()
        text_parts = {}
        answered, produced, exempt, refused, handed_off = False, False, False, False, False
        try:
            async with asyncio.timeout(MODEL_DEADLINE), httpx.AsyncClient(
                    timeout=httpx.Timeout(300, connect=30), trust_env=False,
                    transport=self.transport, follow_redirects=False) as client:
                if metered:
                    payload, attempt_id, terms = await self.prepare_reply('openai', context['model'], cleared, build)
                handed_off = True
                async with client.stream('POST', RESOURCE + '/responses', json=payload, headers=headers) as response:
                    answered = True
                    if response.status_code != 200:
                        exempt = response.status_code in (401, 403, 429)
                        result.status = 'failed'
                        if response.status_code == 429:
                            result.error = RATE_LIMITED
                            raise Failover('rate_limited', result)
                        result.error = 'big ai didn’t take that request. the owner can check my subscription connection and model setting.'
                        if response.status_code >= 500:
                            raise Failover('overloaded', result)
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
                        key = (event.get('output_index', 0), event.get('content_index', 0))
                        if kind == 'response.output_text.delta':
                            text_parts[key] = text_parts.get(key, '') + event.get('delta', '')
                        elif kind == 'response.output_text.done':
                            text_parts[key] = event.get('text', text_parts.get(key, ''))
                        if event.get('type') not in ('response.completed', 'response.failed', 'response.incomplete'):
                            continue
                        final = event.get('response') or {}
                        if metered:
                            await self.settle_reply(attempt_id, terms, final, complete=True)
                        result.counters = usage(final)
                        result.status = event['type'].split('.')[1]
                        if refused or any(part.get('type') == 'refusal' for item in final.get('output', [])
                                          if item.get('type') == 'message' for part in item.get('content', [])):
                            result.status, result.error, result.failover = 'failed', REFUSED, 'refusal'
                            return result
                        if result.status != 'completed':
                            # A used-up plan answers 200, then fails the stream with a usage-limit code (2026-11-23).
                            error = final.get('error')
                            if not produced and 'usage_limit' in str(error.get('code') if isinstance(error, dict) else ''):
                                exempt, result.error = True, RATE_LIMITED
                                raise Failover('usage_limit', result)
                            result.error = 'big ai didn’t finish that reply. check usage or try again in a bit.'
                            return result
                        output = ''.join(part.get('text', '') for item in final.get('output', [])
                                         if item.get('type') == 'message' for part in item.get('content', [])
                                         if part.get('type') == 'output_text')
                        # Plan streaming may omit output items from the terminal event.
                        # Only use accumulated text once response.completed confirms success.
                        output = output or ''.join(text_parts[key] for key in sorted(text_parts))
                        return parse_reply(result, output, context)
        except (TimeoutError, httpx.HTTPError, ValueError, KeyError, TypeError) as exc:
            if metered and not handed_off:
                raise
            result.error = CUT_OFF
            if not answered and isinstance(exc, (TimeoutError, httpx.HTTPError)):  # Before any response at all.
                raise Failover('connection', result) from None
        finally:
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
        metered = self.metered_reply
        if not metered and (self.claude_spend_guard or context.get('claude_spend_guard') is True):
            raise Failover('spend_guard')
        if not metered and (latch := self.latched()):
            raise Failover(latch['reason'])
        budget = self.lab_reply_budget
        key = self.reply_keys.get('claude') if metered else budget.claim() if budget is not None else claude_key()
        if metered and 'ANTHROPIC_CUSTOM_HEADERS' in os.environ:
            raise PermitInvalid('unpriced Claude headers')
        if metered and (not isinstance(key, str) or not key.strip()):
            raise Failover('auth')
        if budget is not None and key is None:
            raise Failover('spend_guard')
        if key is None:  # Like a refused key: skipped a while, and the owner hears why (see Fri.owner_reviews).
            self.claude_off = (time.monotonic() + CLAUDE_LATCH, 'auth', time.time())
            raise Failover('auth')
        try:  # Only when it's needed (the SDK costs memory), and off the event loop: the first import takes ~0.4 s.
            anthropic = sys.modules.get('anthropic') or await asyncio.to_thread(importlib.import_module, 'anthropic')
        except Exception:
            raise Failover('connection') from None
        payload = None if metered else await cleared()
        result = ChatResult(status='failed', error=FIZZLED, model=model, effort=effort, provider='claude')
        flat = False
        while True:
            if not metered:
                try:
                    request = claude_request(payload, context, model, effort, flat)
                except ValueError:
                    result.error = IMAGE_LINK
                    return result
            if budget is not None:
                request.pop('betas', None)
                request.pop('fallbacks', None)
                if not budget.covers(request):
                    raise Failover('spend_guard')
            opened, finished, handed_off = False, False, False
            try:
                sdk_args = ({'base_url': 'https://api.anthropic.com',
                             'http_client': anthropic.DefaultAsyncHttpxClient(trust_env=False, follow_redirects=False)}
                            if metered else budget.sdk_args() if budget is not None else
                            {'http_client': anthropic.DefaultAsyncHttpxClient(trust_env=False)})
                async with asyncio.timeout(MODEL_DEADLINE), anthropic.AsyncAnthropic(
                        api_key=key, max_retries=0, **sdk_args) as client:
                    if metered:
                        def build(payload, model):
                            body = claude_request(payload, context, model, effort, flat, metered=True)
                            if (set(body) != {'model', 'max_tokens', 'messages', 'system', 'output_config',
                                              'inference_geo', 'service_tier', 'speed'} or
                                    type(body['max_tokens']) is not int or
                                    (body['model'], body['max_tokens'], body['inference_geo'], body['service_tier'], body['speed'])
                                    != (model, 16000, 'global', 'standard_only', 'standard') or
                                    any(key != 'cache_control' or marker != {'type': 'ephemeral'}
                                        for key, marker in cache_markers(body))):
                                raise PermitInvalid('unpriced Claude body')
                            return body
                        request, attempt_id, terms = await self.prepare_reply(
                            'claude', model, cleared, build, 'flat_retry' if flat else 'reply')
                        model = terms['model']
                    handed_off = True
                    async with client.beta.messages.stream(**request) as stream:
                        opened = True
                        async for event in stream:
                            if event.type == 'message_stop':
                                finished = True
                        message = await stream.get_final_message()
                break
            except Exception as exc:  # Any failure (API, a dropped or malformed stream) is a failed reply, never a dead turn.
                if metered and not handed_off:
                    raise
                if (budget is None and not opened and not flat and isinstance(exc, anthropic.BadRequestError) and
                        ('grammar is too large' in str(exc) or 'too complex' in str(exc))):
                    # The offered actions' grammar is too large: flat, once, after the turn's full checks again.
                    flat, payload = True, None if metered else await cleared()
                    continue
                reason = None if opened else claude_failover(anthropic, exc)
                LOG.info('Claude attempt: model=%s stop_reason=None cache_read=0 failover=%s', model, reason)
                if reason in ('billing', 'auth'):
                    self.claude_off = (time.monotonic() + CLAUDE_LATCH, reason, time.time())
                if reason:
                    result.error = RATE_LIMITED if reason in ('rate_limited', 'billing') else CUT_OFF
                    raise Failover(reason, result) from None
                return result
        if metered:
            await self.settle_reply(attempt_id, terms, message.model_dump(), complete=finished and message.stop_reason is not None)
        data = message.usage
        cached, created = data.cache_read_input_tokens or 0, data.cache_creation_input_tokens or 0
        result.counters = {'input_tokens': data.input_tokens + cached + created, 'output_tokens': data.output_tokens,
                           'cached_input_tokens': cached, 'reasoning_output_tokens': None}
        # shortcut: priced as the model asked for, even when the server's refusal fallback answered on another.
        result.cost_micros = cost_micros(model, data.input_tokens, data.output_tokens, cached, created)
        result.model = message.model or model
        LOG.info('Claude attempt: model=%s stop_reason=%s cache_read=%s failover=None', result.model,
                 message.stop_reason, cached)
        if not finished or message.stop_reason is None:
            result.error = CUT_OFF
            return result
        if message.stop_reason == 'refusal':  # A content decision, even after the server's fallback: never retried.
            result.error, result.failover = REFUSED, 'refusal'
            return result
        if message.stop_reason != 'end_turn':
            return result
        result.status, result.error = 'completed', ''
        output = ''.join(block.text for block in message.content if block.type == 'text')
        result = parse_reply(result, flat_action(output) if flat else output, context)
        if budget is not None and result.status == 'completed' and result.reply:
            budget.completed(result.model)
        return result
