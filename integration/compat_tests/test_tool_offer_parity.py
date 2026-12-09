"""Actions.available() for an owner DM, a member DM, a public channel and an invitation, byte for byte what it was
(fixture from d7309fc): the turns the replay scenarios don't reach."""

import asyncio
import hashlib
import json
import re
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import discord
import pytest

from compat_tests.fri_actions_helpers import harness
from fri.fri_actions import Actions

BASELINE = json.loads((Path(__file__).parents[2] / 'tests' / 'fixtures' / 'tool_registry_parity.json').read_text())
NOW = re.compile(r'("utc_(?:now|date)": )"[^"]*"')  # Real clock readings; the fixture keeps a placeholder.
CATALOG = {'actions': ['play', 'pause', 'volume', 'skip']}
WEB = {'web_search_enabled': True}


def dm():
    return Mock(spec=discord.DMChannel)


def text():
    return Mock(spec=discord.TextChannel)


PLAY = 'fri play some music and send me a picture of a cat'
# (name, user, channel, public, event channel, message, agent state, extras)
CASES = [
    ('owner dm', 10, 999, False, dm, PLAY, WEB, {}),
    ('owner dm, private evidence', 10, 999, False, dm, PLAY, WEB, {'private_evidence': True}),
    ('owner dm, no web', 10, 999, False, dm, 'fri play some music', {}, {}),
    ('member dm reminders', 20, 999, False, dm, 'fri cancel my reminder to update the mods', {}, {'dms': True}),
    ('member dm reminders, private evidence', 20, 999, False, dm, 'fri remind me later', {},
     {'dms': True, 'private_evidence': True}),
    ('public channel', 20, 1, True, text, 'fri what did we say earlier about games, search the chat history', WEB, {}),
    ('public, pending web', 20, 1, True, text, 'fri play it', WEB, {'research': True}),
    ('invitation inside', 20, 1, True, text, 'fri look at this', WEB, {'invitation': False}),
    ('invitation outside', 20, 1, True, text, 'fri look at this', WEB, {'invitation': True, 'research': True}),
]


@pytest.mark.parametrize('case', CASES, ids=lambda case: case[0])
def test_offers_are_what_they_were(case, monkeypatch, tmp_path):
    asyncio.run(offers(case, monkeypatch, tmp_path))


async def offers(case, monkeypatch, tmp_path):
    name, user, channel, public, kind, message, state, extra = case
    fri, agent, _, _ = harness(monkeypatch, tmp_path)
    fri.api = AsyncMock(return_value=CATALOG)
    agent.state.update(state)
    agent.config['support_dms'] = bool(extra.get('dms'))
    actions = Actions(agent, user, channel, public)
    place = kind()
    actions.event = Mock(spec=discord.Message, id=100000000000000001, content=message, channel=place,
                         guild=None if isinstance(place, discord.DMChannel) else SimpleNamespace(id=123))
    actions.message, actions.media_allowed = message, True
    actions.private_evidence = bool(extra.get('private_evidence'))
    if extra.get('research'):
        actions.web_research = [{'query': 'q', 'answer': 'a', 'sources': [], 'checked_at': 'now'}]
    if 'invitation' in extra:
        actions.invitation = SimpleNamespace(outside=extra['invitation'], current=AsyncMock(return_value=True))
    offered = await actions.available()
    if name in ('public, pending web', 'invitation inside'):
        assert offered.pop('history_search') == actions.history.descriptor(await actions.channels())
    assert hashlib.sha256(NOW.sub(r'\1"T"', json.dumps(offered)).encode('utf-8')).hexdigest() == BASELINE['cases'][name]
    await fri.close()
