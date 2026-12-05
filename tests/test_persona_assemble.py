"""fri.persona.assemble in parity mode (C-5a.2): the core texts are the baseline's, the parts come in the I-6 order,
and nothing outside fri/persona builds request text from INSTRUCTIONS. Byte equality with today's requests is
tests/test_persona_golden.py."""

import ast
import copy
import json
from pathlib import Path

import pytest
from persona_contexts import CONTEXTS
from persona_golden_build import GOLDEN, sha

from fri import fri_chat, fri_memes
from fri.kernel.requests import Role
from fri.persona import rules
from fri.persona.assemble import LegacyTurn, Step, assemble, plain
from fri.persona.core import CORE, HASHES, INSTRUCTION, INSTRUCTIONS, PERSONA, VOICE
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
    assert CORE.text == INSTRUCTIONS


def test_the_old_names_still_import():
    assert (fri_chat.VOICE, fri_chat.INSTRUCTIONS) == (VOICE, INSTRUCTIONS)
    assert (fri_memes.PERSONA, fri_memes.INSTRUCTION) == (PERSONA, INSTRUCTION)
    assert fri_chat.CARDS_RULE is rules.CARDS_RULE


@pytest.mark.parametrize('provider', PROVIDERS)
@pytest.mark.parametrize('name', CONTEXTS)
def test_parts_come_in_the_contract_order(name, provider):
    parts = parts_for(name, provider)
    system = [p for p in parts if p.role is Role.SYSTEM]
    rest = parts[len(system):]
    assert parts[0].content is CORE and parts[0].cache  # the core is first, and the first breakpoint
    assert all(p.role is Role.SYSTEM for p in parts[:len(system)]) and rest  # no system text after history or the turn
    assert rules.IMAGES in [p.content for p in system[1:]]  # the rules follow the core, even on a plain turn
    notes = [i for i, p in enumerate(system) if plain(p).startswith(rules.VOICE_NOTES_HEADER)]
    if turn(name).context.get('voice_notes'):
        assert notes and min(notes) > max(i for i, p in enumerate(system) if p.content is not CORE and i not in notes
                                          and p.content is not rules.CLAUDE)
    else:
        assert not notes
    turn_data = rest[-1]  # the turn's user message ends the request
    assert turn_data.role is Role.USER and not turn_data.cache and plain(turn_data).startswith('{')
    assert all(not p.cache for p in rest[:-1][:-1])  # only the last saved answer is a breakpoint
    assert (rules.CLAUDE in [p.content for p in system]) == (provider == 'claude')


@pytest.mark.parametrize('name', [name for name, case in CONTEXTS.items() if case['context'].get('turns')])
def test_history_precedes_the_turn_and_ends_in_a_breakpoint(name):
    rest = [p for p in parts_for(name) if p.role is not Role.SYSTEM]
    assert len(rest) >= 3 and rest[-2].role is Role.ASSISTANT
    assert rest[-2].cache == bool(isinstance(rest[-2].content, str) and rest[-2].content)


def test_a_tool_step_has_the_core_and_the_turn_but_no_voice_notes_rules_or_images():
    assert turn('voice_notes').context['voice_notes'] and turn('attached_image').context['images']
    for name in ('voice_notes', 'attached_image', 'link_cards'):
        parts = parts_for(name, step=Step.tool)
        system = [p for p in parts if p.role is Role.SYSTEM]
        assert [p.content for p in system] == [CORE]
        assert not any(rules.VOICE_NOTES_HEADER in plain(p) for p in parts)
        assert not any(p.images for p in parts)
        assert parts[-1].role is Role.USER


def test_parity_mode_takes_no_recalled_rows_offered_tools_or_bundles():
    for extra in ({'recalled': ('x',)}, {'offered': ('x',)}, {'bundles': ('x',)}):
        with pytest.raises(ValueError):
            assemble(Step.single, LegacyTurn({'turns': []}, {}, False, str), provider='chatgpt', **extra)


def test_nothing_outside_persona_builds_request_text_from_the_core():
    stray = [path.relative_to(SRC).as_posix() for path in SRC.rglob('*.py')
             if 'persona' not in path.relative_to(SRC).parts and 'INSTRUCTIONS +' in path.read_text(encoding='utf-8')]
    assert stray == []


def test_the_turn_is_encoded_by_the_encoder_it_carries():
    """fri_eval.ascii_baseline swaps fri_chat.model_json; the adapter reads it at call time and persona uses it."""
    context = {'turns': [{'input': 'hi', 'reply': 'yo'}]}
    parts = assemble(Step.tool, LegacyTurn(context, {'message': 'x'}, False, lambda value: 'ENC'), provider='chatgpt')
    assert [plain(p) for p in parts[1:]] == ['ENC', 'yo', 'ENC']


def voice_notes_refs(source):
    """Every way a module can reach `rules.voice_notes`: an attribute `x.voice_notes` (with its call's argument when
    called), a `from ... import voice_notes` under any alias, or a `getattr`/`attrgetter` naming it."""
    tree = ast.parse(source)
    called = {id(n.func): ast.unparse(n.args[0]) if n.args else '' for n in ast.walk(tree) if isinstance(n, ast.Call)}
    refs = []
    for n in ast.walk(tree):
        if isinstance(n, ast.Attribute) and n.attr == 'voice_notes':
            refs.append(called.get(id(n), 'reference'))
        elif isinstance(n, ast.ImportFrom) and any(a.name == 'voice_notes' for a in n.names):
            refs.append('import')
        elif (isinstance(n, ast.Call) and getattr(n.func, 'id', getattr(n.func, 'attr', None)) in ('getattr', 'attrgetter')
              and any(isinstance(a, ast.Constant) and a.value == 'voice_notes' for a in n.args)):
            refs.append('getattr')
    return refs


def test_voice_notes_text_becomes_fixed_at_one_site_with_the_contexts_field():
    """rules.voice_notes wraps a variable as `Fixed`; this keeps it from becoming a general way to make text Fixed."""
    sites = {path.relative_to(SRC).as_posix(): refs for path in SRC.rglob('*.py')
             if path.relative_to(SRC).as_posix() != 'persona/rules.py'
             and (refs := voice_notes_refs(path.read_text(encoding='utf-8')))}
    assert sites == {'persona/assemble.py': ["context['voice_notes']"]}


@pytest.mark.parametrize('source,refs', [
    ("rules.voice_notes(context['voice_notes'])\nrules.voice_notes(other)", ["context['voice_notes']", 'other']),
    ("r.voice_notes(other)", ['other']),
    ("wrap = rules.voice_notes", ['reference']),
    ("from fri.persona.rules import voice_notes as wrap\nwrap(other)", ['import']),
    ("from .rules import voice_notes", ['import']),
    ("getattr(rules, 'voice_notes')(other)", ['getattr']),
    ("operator.attrgetter('voice_notes')(rules)(other)", ['getattr']),
    ("notes = config['voice_notes']\nvoice_notes = notes", []),
])
def test_the_voice_notes_site_check_catches_every_way_to_reach_it(source, refs):
    assert voice_notes_refs(source) == refs
