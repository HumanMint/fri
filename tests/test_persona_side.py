"""fri.persona.side (C-6): the meme, presence and patch-notes instructions come from one persona module, byte for byte.
The pins were computed from the code before the move (each module's own text, joined as its call site did)."""

import asyncio
import hashlib
from types import SimpleNamespace

import pytest

from fri import fri_memes, fri_patch_notes, fri_presence
from fri.kernel.evidence import Fixed
from fri.persona import assemble, joined, side
from fri.persona.core import CHAT_LINE, INSTRUCTION, PATCH_NOTES, PRESENCE_INSTRUCTION

NOTE = 'synthetic owner note: keep it dry'
PINS = {
    'meme': 'cc32e3a1e8211b73e806cf17c39977c9a056debc0a2ba99cf1f6e62d0ddeaead',
    'meme_chat': '452434f2bf049b67ec1f261ebfecb9b0553ed2796f179cb3688c77c561461079',
    'presence': '8ca922e1e77eb5fffed9e87257446d3612d243f3ee9ac43a7b562db1fbe049a3',
    'patch_notes': 'a26456f6d3fec56393553116d0b85b5023bfcbfbccd1247b6b0446bfdc09bf0b',
    'patch_notes_voice': '96070c6aac9e1500b44f66a431aa7e7c0606937992626e226aaefaa4134ebecc',
}
SENTINEL = 'sentinel instruction'


def sha(text):
    return hashlib.sha256(text.encode()).hexdigest()


def test_every_instruction_variant_keeps_its_bytes():
    got = {
        'meme': joined(side('meme', {'chat_line': False})),
        'meme_chat': joined(side('meme', {'chat_line': True})),
        'presence': joined(side('presence', {})),
        'patch_notes': joined(side('patch_notes', {'voice_notes': ''})),
        'patch_notes_voice': joined(side('patch_notes', {'voice_notes': NOTE})),
    }
    assert {name: sha(text) for name, text in got.items()} == PINS


def test_the_old_names_still_import_the_moved_texts():
    assert (fri_memes.CHAT_LINE, fri_memes.INSTRUCTION) == (CHAT_LINE, INSTRUCTION)
    assert fri_presence.INSTRUCTION is PRESENCE_INSTRUCTION and fri_patch_notes.PATCH_NOTES is PATCH_NOTES


def test_an_unknown_surface_raises():
    with pytest.raises(ValueError, match='unknown persona surface'):
        side('reply', {})


class Stop(Exception):
    pass


def run_meme(chat_line):
    seen = []

    async def run(role, instruction, data, schema, **kwargs):
        seen.append((role, instruction))
        raise Stop
    memes = fri_memes.Memes.__new__(fri_memes.Memes)
    memes.agent = SimpleNamespace(forgotten={}, run=run, config={'voice_notes': NOTE})
    message = SimpleNamespace(author=SimpleNamespace(id=1), channel=SimpleNamespace(id=2), content='a line')
    with pytest.raises(Stop):
        asyncio.run(memes.inspect(message, [], None, ['earlier line'] if chat_line else None))
    return seen[0]


def run_presence():
    seen = []

    async def run(role, instruction, data, schema, **kwargs):
        seen.append((role, instruction))
        raise Stop

    async def sample():
        return {}, {}
    presence = fri_presence.Presence.__new__(fri_presence.Presence)
    presence.agent = SimpleNamespace(run=run, config={'voice_notes': NOTE})
    presence.save, presence.sample = lambda state: None, sample
    with pytest.raises(Stop):
        asyncio.run(presence.generate({'recent': []}))
    return seen[0]


def run_notes(voice_notes):
    seen = []

    async def analyze(chat, instruction, data, model, effort, schema):
        seen.append(instruction)
        return {'notes': 'x'}, {}, 'completed'
    import fri.fri_agent_model as model_module
    original, model_module.analyze = model_module.analyze, analyze
    try:
        asyncio.run(fri_patch_notes.draft('0.7.0', 'facts', chat=None, model='m', effort='e', voice_notes=voice_notes))
    finally:
        model_module.analyze = original
    return seen[0]


@pytest.mark.parametrize('surface', ['meme', 'presence', 'patch_notes'])
def test_a_replaced_side_reaches_the_model_call(monkeypatch, surface):
    module = {'meme': fri_memes, 'presence': fri_presence, 'patch_notes': fri_patch_notes}[surface]
    # Patch `side` itself and keep the real `joined`, so a call site that bypasses `side` fails here.
    monkeypatch.setattr(module, 'side', lambda surface, data: (assemble.Part(assemble.Role.system, Fixed(SENTINEL)),))
    got = {'meme': lambda: run_meme(False)[1], 'presence': lambda: run_presence()[1],
           'patch_notes': lambda: run_notes('')}[surface]()
    assert got == SENTINEL


def test_the_real_side_gives_the_model_call_todays_strings():
    assert run_meme(False) == ('meme', INSTRUCTION)
    assert run_meme(True) == ('meme', INSTRUCTION + CHAT_LINE)
    assert run_presence() == ('status', PRESENCE_INSTRUCTION)
    assert sha(run_notes('')) == PINS['patch_notes'] and sha(run_notes(NOTE)) == PINS['patch_notes_voice']


def test_presence_carries_no_voice_notes():
    assert sha(run_presence()[1]) == PINS['presence'] and NOTE not in run_presence()[1]
    assert assemble.side('presence', {'voice_notes': NOTE}) == side('presence', {})
