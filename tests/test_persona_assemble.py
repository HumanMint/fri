"""fri.persona.assemble in parity mode (C-5a.2): the core texts are the baseline's, the parts come in the I-6 order,
and nothing outside fri/persona builds request text from INSTRUCTIONS. Byte equality with today's requests is
tests/test_persona_golden.py."""

import copy
import json
from pathlib import Path

import pytest
from persona_contexts import CONTEXTS
from persona_golden_build import GOLDEN, sha

from fri import fri_chat, fri_memes
from fri.persona import rules
from fri.persona.assemble import FOLLOWUP_VOICE, FollowUp, LegacyTurn, Role, Step, assemble, plain
from fri.persona.core import (
    CORE,
    HASHES,
    INSTRUCTION,
    INSTRUCTIONS,
    PERSONA,
    PIECES,
    VOICE,
)
from fri.privacy import clean

SRC = Path(__file__).resolve().parents[1] / 'src' / 'fri'
PROVIDERS = ('chatgpt', 'claude')


def turn(name):
    case = CONTEXTS[name]
    return fri_chat.legacy_turn(clean(case['text'], 4000), copy.deepcopy(case['context']))


def parts_for(name, provider='chatgpt', step=Step.single):
    return assemble(step, turn(name), provider=provider)


def test_core_hashes_are_the_baseline():
    texts = {'VOICE': VOICE, 'INSTRUCTIONS': INSTRUCTIONS, 'PERSONA': PERSONA, 'INSTRUCTION': INSTRUCTION}
    assert {key: sha(value) for key, value in texts.items()} == HASHES
    pinned = json.loads((GOLDEN / 'SOURCE.json').read_text(encoding='utf-8'))['sha256']
    assert HASHES == {key: pinned[key if key in pinned else f'fri_memes.{key}'] for key in HASHES}
    assert CORE == INSTRUCTIONS


def test_the_old_names_still_import():
    assert (fri_chat.VOICE, fri_chat.INSTRUCTIONS) == (VOICE, INSTRUCTIONS)
    assert (fri_memes.PERSONA, fri_memes.INSTRUCTION) == (PERSONA, INSTRUCTION)
    assert fri_chat.CARDS_RULE is rules.CARDS_RULE


@pytest.mark.parametrize('provider', PROVIDERS)
@pytest.mark.parametrize('name', CONTEXTS)
def test_parts_come_in_the_contract_order(name, provider):
    parts = parts_for(name, provider)
    system = [p for p in parts if p.role is Role.system]
    rest = parts[len(system):]
    assert parts[0].content is CORE and parts[0].cache  # the core is first, and the first breakpoint
    assert all(p.role is Role.system for p in parts[:len(system)]) and rest  # no system text after history or the turn
    assert rules.IMAGES in [p.content for p in system[1:]]  # the rules follow the core, even on a plain turn
    notes = [i for i, p in enumerate(system) if plain(p).startswith(rules.VOICE_NOTES_HEADER)]
    if turn(name).context.get('voice_notes'):
        assert notes and min(notes) > max(i for i, p in enumerate(system) if p.content is not CORE and i not in notes
                                          and p.content is not rules.CLAUDE)
    else:
        assert not notes
    turn_data = rest[-1]  # the turn's user message ends the request
    assert turn_data.role is Role.user and not turn_data.cache and plain(turn_data).startswith('{')
    assert all(not p.cache for p in rest[:-1][:-1])  # only the last saved answer is a breakpoint
    assert (rules.CLAUDE in [p.content for p in system]) == (provider == 'claude')


@pytest.mark.parametrize('name', [name for name, case in CONTEXTS.items() if case['context'].get('turns')])
def test_history_precedes_the_turn_and_ends_in_a_breakpoint(name):
    rest = [p for p in parts_for(name) if p.role is not Role.system]
    assert len(rest) >= 3 and rest[-2].role is Role.assistant
    assert rest[-2].cache == bool(isinstance(rest[-2].content, str) and rest[-2].content)


def test_a_tool_step_has_the_core_and_the_turn_but_no_voice_notes_rules_or_images():
    assert turn('voice_notes').context['voice_notes'] and turn('attached_image').context['images']
    for name in ('voice_notes', 'attached_image', 'link_cards'):
        parts = parts_for(name, step=Step.tool)
        system = [p for p in parts if p.role is Role.system]
        assert [p.content for p in system] == [CORE]
        assert not any(rules.VOICE_NOTES_HEADER in plain(p) for p in parts)
        assert not any(p.images for p in parts)
        assert parts[-1].role is Role.user


@pytest.mark.parametrize('step', list(Step))
@pytest.mark.parametrize('provider', PROVIDERS)
def test_followup_preserves_original_assembly(step, provider):
    ctx = turn('casual')
    before = assemble(step, ctx, offered=('read_recent',), provider=provider)
    ctx.context['follow_up'] = FollowUp('exam')
    after = assemble(step, ctx, offered=('read_recent',), provider=provider)
    if step is Step.tool:
        assert after == before
    else:
        assert plain(after[0]) == plain(before[0]).replace('need the answer.', 'need the answer. ' + FOLLOWUP_VOICE, 1)
        assert plain(after[0]).count(FOLLOWUP_VOICE) == 1
        assert after[0].role == before[0].role and after[0].cache == before[0].cache
        assert after[1:-1] == before[1:-1]
        assert (after[-1].role, after[-1].cache, after[-1].images) == (before[-1].role, before[-1].cache, before[-1].images)
        assert json.loads(plain(after[-1])) == {**json.loads(plain(before[-1])), 'follow_up': 'exam'}


def test_the_turn_is_encoded_by_the_encoder_it_carries():
    """fri_eval.ascii_baseline swaps fri_chat.model_json; the adapter reads it at call time and persona uses it."""
    context = {'turns': [{'input': 'hi', 'reply': 'yo'}]}
    parts = assemble(Step.tool, LegacyTurn(context, {'message': 'x'}, False, lambda value: 'ENC'), provider='chatgpt')
    assert [plain(p) for p in parts[1:]] == ['ENC', 'yo', 'ENC']


TOOLS = sorted({tool for piece in PIECES for tool in piece.tools})
SECTIONS = [piece for piece in PIECES if piece.tools]


def test_the_pieces_concatenate_back_to_instructions_exactly():
    assert VOICE + ''.join(piece.text for piece in PIECES) == INSTRUCTIONS == CORE
    assert sha(INSTRUCTIONS) == HASHES['INSTRUCTIONS'] and sha(VOICE) == HASHES['VOICE']
    assert TOOLS and len({piece.name for piece in PIECES if piece.tools}) == len(SECTIONS)
