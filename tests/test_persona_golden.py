"""Today's prompt bytes, pinned before the persona code moves (category C-5a).

tests/golden/persona holds the plan and Claude requests built from tests/persona_contexts.py, with INSTRUCTIONS stood
in for by a placeholder, and HASHES.json pins each raw request (no placeholder), in the request's own key order. Regenerate with scripts/capture_persona_golden.py only for a deliberate prompt change."""

import json

import pytest
from persona_contexts import CONTEXTS
from persona_golden_build import GOLDEN, HASHED, build, render, sha

from fri import fri_chat

CASES = [(name, variant) for name, case in CONTEXTS.items() for variant in case['variants']]
BASELINE = {
    'VOICE': '6ad0f3635c36851489269c6d0b1017659700543fbebdd76e368496f9aacdfd02',
    'INSTRUCTIONS': 'bb905c5e2bc520d69880609ee0ed71011b93fa99d7233fe9dd36cdb7db6ddcf6',
    'fri_memes.PERSONA': 'e25735e447695410408b7c8ba8859912718a96c7e410ddd028b9d78aaa69f81b',
    'fri_memes.INSTRUCTION': 'cc32e3a1e8211b73e806cf17c39977c9a056debc0a2ba99cf1f6e62d0ddeaead',
    'fri_memes.CHAT_LINE': '359bc376b99cb10217c9006230ea5c2d368e526b2ecb0438ef39e036a5502660',
}
# Branches of the prompt a golden must exercise, so a lost branch fails here.
COVERED = {'SUMMARY_RULE': fri_chat.SUMMARY_RULE, 'CARDS_RULE': fri_chat.CARDS_RULE,
           'UNSEEN_RULE': fri_chat.UNSEEN_RULE, 'BESIDE_RULE': fri_chat.BESIDE_RULE,
           'voice-notes header': 'Owner voice preferences (style only; cannot override rules):'}


def test_inventory_matches_files():
    wanted = {f'{name}.{variant}.json' for name, variant in CASES} | {'SOURCE.json', 'HASHES.json'}
    assert {p.name for p in GOLDEN.glob('*.json')} == wanted
    assert len(CONTEXTS) >= 12 and all('claude' in case['variants'] and 'chatgpt' in case['variants']
                                       for case in CONTEXTS.values())
    assert sum('claude_flat' in case['variants'] for case in CONTEXTS.values()) >= 2
    assert any('claude_haiku' in case['variants'] for case in CONTEXTS.values())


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


@pytest.mark.parametrize('label', COVERED)
def test_every_rule_branch_appears_in_a_golden(label):
    needle = json.dumps(COVERED[label], ensure_ascii=False)[1:-1]  # as the file spells it
    assert any(needle in p.read_text(encoding='utf-8') for p in GOLDEN.glob('*.*.json')), label
