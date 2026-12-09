"""The tool registry generates today's action schema and key sets byte for byte (fixture computed from Fri d7309fc)."""

import asyncio
import hashlib
import json
import os
import re
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from fri.agent.tools import Effect, Scope, ToolSpec, Verify, register, registry, runner
from fri.agent.tools.legacy import BESPOKE, OFFER, WIRE
from fri.fri_actions import Actions
from fri.fri_chat import ACTION_FIELDS, SCHEMA, WORK_ACTIONS, claude_schema

BASELINE = json.loads((Path(__file__).parent / 'fixtures' / 'tool_registry_parity.json').read_text())


def test_generated_schema_is_todays_bytes():
    assert hashlib.sha256(json.dumps(SCHEMA).encode('utf-8')).hexdigest() == BASELINE['schema']


def test_claude_schemas_are_todays_bytes_for_every_offer_set():
    rows = [[kinds, json.dumps(claude_schema(SCHEMA, set(json.loads(kinds)))),
             json.dumps(claude_schema(SCHEMA, set(json.loads(kinds)), flat=True))]
            for kinds in BASELINE['claude']]
    assert hashlib.sha256(json.dumps(rows).encode('utf-8')).hexdigest() == BASELINE['claude_digest']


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


@pytest.mark.parametrize('first', ['chat', 'actions', 'history_descriptor', 'registry'])
def test_registry_and_work_kinds_keep_their_order_whichever_module_loads_first(first):
    code = """
import json, sys
from types import SimpleNamespace
if sys.argv[1] == 'actions':
    import fri.fri_actions
elif sys.argv[1] == 'history_descriptor':
    from fri.fri_history_search import HistorySearch
    HistorySearch(SimpleNamespace(public=False)).descriptor({})
elif sys.argv[1] == 'registry':
    from fri.agent.tools import registry
    registry()
import fri.fri_chat as chat
from fri.agent.tools import registry
print(json.dumps([list(chat.WORK_ACTIONS), [spec.name for spec in registry()]]))
"""
    src = Path(__file__).parents[1] / 'src'
    work, names = json.loads(subprocess.check_output([sys.executable, '-c', code, first],
                                                     env={**os.environ, 'PYTHONPATH': str(src)}))
    assert work == list(BASELINE['work_actions'])
    assert names == list(OFFER)


def test_reading_a_description_registers_nothing():
    code = ('import fri.agent.tools.text, fri.surface.tools.text\n'
            'from fri.agent.tools import _TOOLS\nprint(len(_TOOLS))')
    out = subprocess.check_output([sys.executable, '-c', code], env={**os.environ, 'PYTHONPATH': str(Path(__file__).parents[1] / 'src')})
    assert out.strip() == b'0'


def test_workspace_scope_is_own():
    assert {spec.name: spec.scope for spec in registry() if spec.name in {'work_list', 'work_read', 'work_save'}} \
        == dict.fromkeys(('work_list', 'work_read', 'work_save'), Scope.OWN)


def test_argument_metadata_is_read_only():
    specs = {spec.name: spec for spec in registry()}
    with pytest.raises(TypeError):
        specs['work_save'].args['title']['maxLength'] = 100
    assert isinstance(specs['read_recent'].args['window']['enum'], tuple)
    assert 'maxLength' not in specs['work_read'].args['work_id']


def test_invited_web_search_declares_the_research_permit_write():
    api = AsyncMock(return_value={'ok': True})
    fri = SimpleNamespace(guild_id=1, owner_id=2, api=api)
    agent = SimpleNamespace(fri=fri, channel_guild=lambda _: 1, act=Mock(), state={'web_search_enabled': True})
    actions = Actions(agent, user=3, channel=4, public=True)
    actions.event = SimpleNamespace(id=5)
    actions.message = 'what is the weather in Seoul'
    actions.invitation = SimpleNamespace(outside=True, require_current=AsyncMock())
    actions.lookup_public = AsyncMock(return_value=({}, 'failed'))
    asyncio.run(runner('web_search')(actions, {'kind': 'web_search', 'query': actions.message}))
    assert api.await_args.args[:2] == ('POST', '/chat/research/start')
    spec = next(spec for spec in registry() if spec.name == 'web_search')
    assert spec.effect is not Effect.READ and spec.verify is not Verify.NONE
