"""The only code that puts Fri's persona into a model request (I-6), in parity mode: today's bytes, on both providers.

`assemble` returns ordered parts. Request scaffolding (the wire role names, the cache mark, the model, effort, schema)
is not text here: a part carries a `Role` and a `cache` mark, and each provider's adapter in fri_chat writes the wire
fields. Parity mode is items 1-3 and 6-7 of I-6; the growth slot (4) and the tools' text (5) are absent."""

from __future__ import annotations

import enum
from dataclasses import dataclass
from typing import Callable

from fri.kernel.evidence import Fixed

from . import rules
from .core import (
    CORE,
    MEME,
    MEME_CHAT_LINE,
    PATCH_NOTES_TASK,
    PATCH_NOTES_VOICE,
    PRESENCE,
    core_for,
)

# Off: every turn gets the whole core, today's bytes. On: a tool section only when one of its tools is offered. Stays off
# until B's per-turn offers (I-4) feed `offered` and an eval with and without the change has run.
SEND_OFFERED_SECTIONS_ONLY = False

FOLLOWUP_VOICE = ('One exception: if the turn data has a follow_up, you may ask about it once, offhand and after '
                  'answering what they actually said ("so did the interview happen"); if they don\'t pick it up, let it go.')


@dataclass(frozen=True)
class FollowUp:
    """A closed event label supplied only after the caller has validated its claim."""

    event: str

    def __post_init__(self):
        if self.event not in ('exam', 'interview'):
            raise ValueError('Invalid follow-up event')


class Step(enum.Enum):
    single = 'single'  # today's one call: words and action together
    tool = 'tool'  # a tool step: the core, the history and the turn, no rules, voice notes or images
    speak = 'speak'  # the speak step: parity mode builds it as `single`


class Role(enum.Enum):
    system = 'system'
    user = 'user'
    assistant = 'assistant'


@dataclass(frozen=True)
class Part:
    role: Role
    content: Fixed | str  # shortcut: history and the turn are plain rendered JSON until B's TurnContext (B-6) is one Readable
    cache: bool = False  # a cache breakpoint ends this part
    images: tuple[str, ...] = ()  # data URLs shown with the last user message


Parts = tuple[Part, ...]


def plain(part: Part) -> str:
    return part.content.text if isinstance(part.content, Fixed) else part.content


@dataclass(frozen=True)
class LegacyTurn:
    """shortcut: today's plain dicts behind one adapter (fri_chat.legacy_turn), the only caller-facing shape until
    B's TurnContext (B-6) lands and `assemble` takes it. `context` is the runtime's context dict, `data` the fields
    of the turn's user message under today's names, `cards` whether a request shows link cards."""

    context: dict
    data: dict
    cards: bool
    encode: Callable[[object], str]  # the context JSON encoder (privacy.model_json; fri_eval's baseline swaps it)
    revision: str | None = None


def render(value, encode) -> str:
    """The one place the context JSON becomes text, for history and the turn alike: the bytes `encode` (model_json)
    gives, as before. Seam: B's turn context becomes one Readable that this renders with `.map`."""
    return encode(value)


def system_parts(context: dict, cards: bool, provider: str, core: Fixed = CORE) -> Parts:
    """Items 1-3: the core, the per-turn rules in today's order, the owner's voice notes, then on Claude the paragraph
    that only its requests carry (it follows the voice notes, as it always did)."""
    chosen = [rules.CARDS] if cards else []
    if context.get('member_summary'):
        chosen.append(rules.SUMMARY)
    if context.get('own_media_not_inspected'):
        chosen.append(rules.BESIDE if context.get('image_sources') else rules.UNSEEN)
    chosen.append(rules.IMAGES)
    if context.get('voice_notes'):
        chosen.append(rules.voice_notes(context['voice_notes']))
    if provider == 'claude':
        chosen.append(rules.CLAUDE)
    return (Part(Role.system, core, cache=True), *(Part(Role.system, rule) for rule in chosen))


def history_parts(context: dict, encode) -> Parts:
    """Item 6: the saved turns as user and assistant messages, the last assistant answer ending a cache breakpoint."""
    parts = []
    for turn in context['turns']:
        response = turn['reply'] if turn.get('response_kind', 'reply') == 'reply' else render({
            'response_decision': turn['response_kind'], 'reaction': turn.get('reaction'),
            'text_sent': False, 'reaction_delivery': 'unverified'}, encode)
        parts += [Part(Role.user, render({'message': turn['input'],
                                          'source': turn.get('source', {'kind': 'legacy_unverified'}),
                                          'message_burst': turn.get('burst', [])}, encode)),
                  Part(Role.assistant, response)]
    if parts and isinstance(parts[-1].content, str) and parts[-1].content:
        parts[-1] = Part(Role.assistant, parts[-1].content, cache=True)
    return tuple(parts)


def assemble(step: Step, ctx: LegacyTurn, recalled=None, offered=(), bundles=None, *, provider: str) -> Parts:
    """Parity mode: today's request parts. `recalled` and `bundles` are for C-5b and refused until then; `offered` only
    matters while SEND_OFFERED_SECTIONS_ONLY is on."""
    if recalled or bundles:
        raise ValueError('parity mode takes no recalled rows or bundles')
    context = ctx.context
    core = core_for(offered) if SEND_OFFERED_SECTIONS_ONLY else CORE
    followup = context.get('follow_up')
    data = ctx.data
    if isinstance(followup, FollowUp) and step is not Step.tool:
        marker = "need the answer."
        core = Fixed(core.text.replace(marker, marker + ' ' + FOLLOWUP_VOICE, 1))
        data = {**ctx.data, 'follow_up': followup.event}
    system = (Part(Role.system, core, cache=True),) if step is Step.tool else system_parts(context, ctx.cards, provider, core)
    images = () if step is Step.tool else tuple(context.get('images') or ())
    growth = (Part(Role.system, '\n' + ctx.revision),) if ctx.revision and step is not Step.tool else ()
    return (*system, *growth, *history_parts(context, ctx.encode), Part(Role.user, render(data, ctx.encode), images=images))


def side(surface: str, data: dict) -> Parts:
    """The instruction of a surface that isn't a reply, in today's order; `data` holds only what changes the text:
    `chat_line` (meme: judging a line of chat) or `voice_notes` (patch notes). Presence carries no voice notes."""
    if surface == 'meme':
        return (Part(Role.system, MEME), *((Part(Role.system, MEME_CHAT_LINE),) if data.get('chat_line') else ()))
    if surface == 'presence':
        return (Part(Role.system, PRESENCE),)
    if surface == 'patch_notes':
        notes = data.get('voice_notes')
        return (Part(Role.system, PATCH_NOTES_VOICE), *((Part(Role.system, rules.patch_notes_voice(notes)),) if notes else ()),
                Part(Role.system, PATCH_NOTES_TASK))
    raise ValueError(f'unknown persona surface {surface!r}')


def joined(parts: Parts) -> str:
    """The parts as the one instruction string the side surfaces pass."""
    return ''.join(map(plain, parts))
