"""The only code that puts Fri's persona into a model request, on both providers.

`assemble` returns ordered parts. Request scaffolding (the wire role names, the cache mark, the model, effort, schema)
is not text here: a part carries a `Role` and a `cache` mark, and each provider's adapter in fri_chat writes the wire
fields."""

from __future__ import annotations

import enum
import json
from dataclasses import dataclass
from typing import Callable

from . import rules
from .core import CHAT_LINE, INSTRUCTION, INSTRUCTIONS, PATCH_NOTES, PRESENCE_INSTRUCTION, VOICE


class Role(enum.Enum):
    system = 'system'
    user = 'user'
    assistant = 'assistant'
    developer = 'developer'  # An instruction after the turn's message; a `system` message on Claude.


@dataclass(frozen=True)
class Part:
    role: Role
    content: str
    cache: bool = False  # a cache breakpoint ends this part
    images: tuple[str, ...] = ()  # data URLs shown with the last user message


Parts = tuple[Part, ...]


@dataclass(frozen=True)
class LegacyTurn:
    """shortcut: today's plain dicts behind one adapter (fri_chat.legacy_turn), the only caller-facing shape until
    a typed turn context replaces it. `context` is the runtime's context dict, `data` the fields
    of the turn's user message under today's names, `cards` whether a request shows link cards."""

    context: dict
    data: dict
    cards: bool
    encode: Callable[[object], str]  # the context JSON encoder (privacy.model_json; fri_eval's baseline swaps it)


def system_parts(context: dict, cards: bool, provider: str, core: str = INSTRUCTIONS) -> Parts:
    """The core, the per-turn rules in today's order, the owner's voice notes, then on Claude the paragraph
    that only its requests carry (it follows the voice notes, as it always did)."""
    chosen = [rules.CARDS_RULE] if cards else []
    if context.get('member_summary'):
        chosen.append(rules.SUMMARY_RULE)
    if context.get('own_media_not_inspected'):
        chosen.append(rules.BESIDE_RULE if context.get('image_sources') else rules.UNSEEN_RULE)
    chosen.append(rules.IMAGES_RULE)
    if context.get('unaddressed_followup'):
        chosen.append(rules.FOLLOWUP_RULE)
    chosen += [rule for key, rule in (('server_lore', rules.LORE_RULE), ('self_model', rules.SELF_MODEL_RULE)) if context.get(key)]
    if context.get('voice_notes'):
        chosen.append(rules.VOICE_NOTES_HEADER + context['voice_notes'])
    if provider == 'claude':
        chosen.append(rules.CLAUDE_ONLY)
    return (Part(Role.system, core, cache=True), *(Part(Role.system, rule) for rule in chosen))


def history_parts(context: dict, encode) -> Parts:
    """The saved turns as user and assistant messages, the last assistant answer ending a cache breakpoint."""
    parts = []
    for turn in context['turns']:
        response = turn['reply'] if turn.get('response_kind', 'reply') == 'reply' else encode({
            'response_decision': turn['response_kind'], 'reaction': turn.get('reaction'),
            'text_sent': False, 'reaction_delivery': 'unverified'})
        parts += [Part(Role.user, encode({'message': turn['input'],
                                          'source': turn.get('source', {'kind': 'legacy_unverified'}),
                                          'message_burst': turn.get('burst', [])})),
                  Part(Role.assistant, response)]
    if parts and isinstance(parts[-1].content, str) and parts[-1].content:
        parts[-1] = Part(Role.assistant, parts[-1].content, cache=True)
    return tuple(parts)


def assemble(ctx: LegacyTurn, *, provider: str) -> Parts:
    """Lessons come last, as an instruction: after every cache breakpoint, and before the turn's tool calls, which the
    adapters add. There they keep their place in each of the turn's requests."""
    context = ctx.context
    lessons = '\n'.join('- ' + json.dumps(row['body']) for row in context.get('lessons') or ())
    return (*system_parts(context, ctx.cards, provider), *history_parts(context, ctx.encode),
            Part(Role.user, ctx.encode(ctx.data), images=tuple(context.get('images') or ())),
            *((Part(Role.developer, rules.LESSONS_RULE.format(lessons=lessons)),) if lessons else ()))


def side(surface: str, data: dict) -> Parts:
    """The instruction of a surface that isn't a reply, in today's order; `data` holds only what changes the text:
    `chat_line` (meme: judging a line of chat) or `voice_notes` (patch notes). Presence carries no voice notes."""
    if surface == 'meme':
        return (Part(Role.system, INSTRUCTION), *((Part(Role.system, CHAT_LINE),) if data.get('chat_line') else ()))
    if surface == 'presence':
        return (Part(Role.system, PRESENCE_INSTRUCTION),)
    if surface == 'patch_notes':
        notes = data.get('voice_notes')
        return (Part(Role.system, VOICE), *((Part(Role.system, rules.PATCH_NOTES_VOICE_HEADER + notes),) if notes else ()),
                Part(Role.system, PATCH_NOTES))
    raise ValueError(f'unknown persona surface {surface!r}')


def joined(parts: Parts) -> str:
    """The parts as the one instruction string the side surfaces pass."""
    return ''.join(part.content for part in parts)
