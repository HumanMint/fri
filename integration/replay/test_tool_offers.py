"""What Actions.available() builds for the replay scenarios' turns is today's, key order and bytes (fixture from d7309fc)."""

import hashlib
import json
import re
from pathlib import Path

import discord

from fri.fri_actions import Actions
from replay.harness import run
from replay.scenarios import SCENARIOS

BASELINE = json.loads((Path(__file__).parents[2] / 'tests' / 'fixtures' / 'tool_registry_parity.json').read_text())
NOW = re.compile(r'("utc_(?:now|date)": )"[^"]*"')  # Real clock readings; the fixture keeps a placeholder.


def test_replay_turns_are_offered_exactly_what_they_were(tmp_path, monkeypatch):
    seen, current = [], ['']
    original = Actions.available

    async def spy(self):
        result = await original(self)
        offered = result.copy()
        if (self.public and isinstance(self.event, discord.Message) and
                len(seen) not in (5, 9)):
            assert offered.pop('history_search') == self.history.descriptor(await self.channels())
        seen.append((current[0], NOW.sub(r'\1"T"', json.dumps(offered))))
        return result
    monkeypatch.setattr(Actions, 'available', spy)
    for scenario in SCENARIOS:
        current[0] = scenario.name
        run(scenario, tmp_path / scenario.name)
    assert hashlib.sha256(json.dumps(seen).encode('utf-8')).hexdigest() == BASELINE['offers_digest']
