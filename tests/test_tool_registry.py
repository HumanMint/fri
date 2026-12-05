"""The tool registry generates today's action schema and key sets byte for byte (fixture computed from Fri d7309fc)."""

import json
import re
from pathlib import Path

import pytest

from fri.agent.tools import Effect, ToolSpec, Verify, register, registry, runner
from fri.agent.tools.legacy import BESPOKE, OFFER, WIRE
from fri.fri_chat import ACTION_FIELDS, SCHEMA, WORK_ACTIONS, claude_schema

BASELINE = json.loads((Path(__file__).parent / 'fixtures' / 'tool_registry_parity.json').read_text())


def test_generated_schema_is_todays_bytes():
    assert json.dumps(SCHEMA) == BASELINE['schema']


@pytest.mark.parametrize('kinds', BASELINE['claude'])
def test_claude_schemas_are_todays_bytes_for_every_offer_set(kinds):
    expected, offered = BASELINE['claude'][kinds], set(json.loads(kinds))
    assert json.dumps(claude_schema(SCHEMA, offered)) == expected['claude']
    assert json.dumps(claude_schema(SCHEMA, offered, flat=True)) == expected['flat']


def test_flat_fields_and_work_kinds_are_todays():
    assert {kind: sorted(fields) for kind, fields in ACTION_FIELDS.items()} == BASELINE['action_fields']
    assert {kind: {key: typ.__name__ for key, typ in fields.items()}
            for kind, fields in WORK_ACTIONS.items()} == BASELINE['work_actions']


def test_registry_lint():
    specs = registry()
    names = [spec.name for spec in specs]
    assert len(names) == len(set(names))
    assert sorted(names) == sorted(BASELINE['kinds'])  # Every kind in today's SCHEMA, exactly once.
    for spec in specs:
        assert type(spec.description) is str and spec.description
        assert spec.effect is Effect.READ or spec.verify is not Verify.NONE
        assert all('ref' not in prop for prop in spec.args.values())  # E-5 adds them with the receipts.
        assert callable(runner(spec.name))


def test_wire_and_offer_orders_name_every_tool_once():
    flat = [kind for group in WIRE for kind in group]
    assert sorted(flat) == sorted(OFFER) == sorted(spec.name for spec in registry())
    assert BESPOKE <= set(flat)
    specs = {spec.name: spec for spec in registry()}
    for group in WIRE:  # Kinds that share a branch have the same arguments.
        assert all(specs[kind].args == specs[group[0]].args for kind in group)


def test_a_tool_with_an_effect_must_say_how_it_is_verified():
    async def offer(actions, offering):
        return None
    with pytest.raises(ValueError, match='verified'):
        ToolSpec('x_tool', 'x', {}, 'own', Effect.SEND, Verify.NONE, offer)
    with pytest.raises(ValueError, match='snake case'):
        ToolSpec('X-tool', 'x', {}, 'own', Effect.READ, Verify.NONE, offer)
    with pytest.raises(ValueError, match='twice'):
        register(registry()[0], runner(registry()[0].name))


def test_only_the_generator_and_claude_schema_read_the_action_union():
    root = Path(__file__).parents[1] / 'src'
    hits = {path.name for path in root.rglob('*.py') if re.search(r"\['action'\]\['anyOf'\]", path.read_text())}
    assert hits == {'fri_chat.py'}  # claude_schema; the generator builds the list itself
