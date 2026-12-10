"""The tool registry generates today's action schema and key sets byte for byte (fixture computed from Fri d7309fc)."""

import asyncio
import hashlib
import json
import re
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

from fri.agent.tools import TOOLS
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


def test_wire_and_offer_orders_name_every_tool_once():
    flat = [kind for group in WIRE for kind in group]
    assert sorted(flat) == sorted(OFFER) == sorted(TOOLS)
    assert list(TOOLS) == list(OFFER)
    assert BESPOKE <= set(flat)
    for group in WIRE:
        assert all(TOOLS[kind].args == TOOLS[group[0]].args for kind in group)


def test_only_the_generator_and_claude_schema_read_the_action_union():
    root = Path(__file__).parents[1] / 'src'
    hits = {path.name for path in root.rglob('*.py') if re.search(r"\['action'\]\['anyOf'\]", path.read_text())}
    assert hits == {'fri_chat.py'}  # claude_schema; the generator builds the list itself


def test_invited_web_search_declares_the_research_permit_write():
    api = AsyncMock(return_value={'ok': True})
    fri = SimpleNamespace(guild_id=1, owner_id=2, api=api)
    agent = SimpleNamespace(fri=fri, channel_guild=lambda _: 1, act=Mock(), state={'web_search_enabled': True})
    actions = Actions(agent, user=3, channel=4, public=True)
    actions.event = SimpleNamespace(id=5)
    actions.message = 'what is the weather in Seoul'
    actions.invitation = SimpleNamespace(outside=True, require_current=AsyncMock())
    actions.lookup_public = AsyncMock(return_value=({}, 'failed'))
    asyncio.run(actions.execute({'kind': 'web_search', 'query': actions.message}))
    assert api.await_args.args[:2] == ('POST', '/chat/research/start')
