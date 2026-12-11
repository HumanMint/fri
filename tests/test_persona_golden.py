"""Today's prompt bytes, pinned before the persona code moves (category C-5a).

tests/golden/persona holds the plan and Claude requests built from tests/persona_contexts.py, with INSTRUCTIONS stood
in for by a placeholder, and HASHES.json pins each raw request (no placeholder), in the request's own key order. Regenerate with scripts/capture_persona_golden.py only for a deliberate prompt change."""

import json

import pytest
from persona_contexts import CONTEXTS
from persona_golden_build import GOLDEN, HASHED, build, render, sha

CASES = [(name, variant) for name, case in CONTEXTS.items() for variant in case['variants']]
BASELINE = {
    'VOICE': '81f74154d672b7dac26cb059a5f065640a3c59a89b8119fc7511fb4982a639c9',
    'INSTRUCTIONS': 'ec4e8347063ab156405da5212d5f49ad6bb566a8c00818b6a65183088cdab766',
    'fri_memes.PERSONA': 'e25735e447695410408b7c8ba8859912718a96c7e410ddd028b9d78aaa69f81b',
    'fri_memes.INSTRUCTION': 'cc32e3a1e8211b73e806cf17c39977c9a056debc0a2ba99cf1f6e62d0ddeaead',
    'fri_memes.CHAT_LINE': '359bc376b99cb10217c9006230ea5c2d368e526b2ecb0438ef39e036a5502660',
}


def test_inventory_matches_files():
    wanted = {f'{name}.{variant}.json' for name, variant in CASES} | {'SOURCE.json', 'HASHES.json'}
    assert {p.name for p in GOLDEN.glob('*.json')} == wanted


@pytest.mark.parametrize('name,variant', CASES)
def test_request_bytes_match_golden(name, variant):
    assert render(build(name, variant)) == (GOLDEN / f'{name}.{variant}.json').read_text(encoding='utf-8')


@pytest.mark.parametrize('name,variant', CASES)
def test_raw_request_hash_matches(name, variant):
    """The placeholder can't hide a changed request: the untokenized bytes, in order, must hash the same."""
    pinned = json.loads((GOLDEN / 'HASHES.json').read_text(encoding='utf-8'))
    assert set(pinned) == {f'{n}.{v}' for n, v in CASES}
    assert sha(render(build(name, variant, raw=True))) == pinned[f'{name}.{variant}']


def test_prompt_text_hashes_are_the_baseline():
    assert {key: sha(text) for key, text in HASHED.items()} == BASELINE
    assert json.loads((GOLDEN / 'SOURCE.json').read_text(encoding='utf-8'))['sha256'] == BASELINE
