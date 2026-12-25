"""The last check before each model request reads the turn's own channel from Discord, not only the cache:
its author's access, and whether everyone can still read it before their words follow them elsewhere."""

import asyncio
import copy
import json

import discord
import pytest

from compat_tests.test_fri_member_profiles import (
    GAMING,
    GENERAL,
    model,
    model_context,
    note,
    turns,
    world,
)
from fri.fri_chat import ChatResult


def deny(channel, user):
    """The channel as Discord has it now: one member kept out by an overwrite the cache hasn't seen."""
    fetched = copy.copy(channel)
    fetched.overwrites = {discord.Object(id=user): discord.PermissionOverwrite(view_channel=False)}
    return fetched


@pytest.mark.parametrize('denied', [False, True])
def test_words_said_where_discord_keeps_someone_out_stay_there(monkeypatch, tmp_path, denied):
    # The cache still shows #general open to everyone (fri #97).
    async def scenario():
        w = world(monkeypatch, tmp_path)
        general = w.channels[GENERAL]
        if denied:
            general.guild.fetch_channel.side_effect = lambda cid: (
                deny(general, 30) if cid == GENERAL else w.channels[cid])

        async def respond(text, context):
            return ChatResult(status='completed', reply='noted', notes=note('I like private jazz', 'music')
                              if 'jazz' in text else [])
        model(w, respond)
        try:
            _, saved, _ = await w.say(GENERAL, 'fri I like private jazz')
            assert turns(w)[-1]['audience'] == ('conversation' if denied else 'server')
            assert saved['memory_scope'] == ('conversation' if denied else 'server')
            await w.say(GAMING, 'fri recommend me something')
            seen = json.dumps(model_context(w), default=str)
            assert ('private jazz' in seen) is not denied  # Neither the note nor the raw elsewhere row.
        finally:
            await w.fri.close()
    asyncio.run(scenario())
