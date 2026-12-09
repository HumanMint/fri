from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import discord

ERASURES = ['local', 'gene', 'someone else']


def erasing(agent, store, erasure):
    """Their "forget me" through Fri, or their erasure through the panel, Gene or Red (their revision moves). Or
    another member's, which changes nothing for them."""
    def erase():
        if erasure == 'local':
            agent.forget(20, erased=True)
        elif erasure == 'gene':
            store.personal_control('20', 'disable')
        else:
            agent.forget(30, erased=True)
            store.personal_control('30', 'disable')
    return erase


def direct(fri, agent, rows):
    """environment()'s member 20, in a DM with Fri instead (DMs on)."""
    @asynccontextmanager
    async def typing():
        yield
    channel = Mock(spec=discord.DMChannel, guild=None, id=555, recipient=SimpleNamespace(id=20), typing=typing, history=None)
    channel.fetch_message = AsyncMock(side_effect=lambda mid: rows[mid])
    get_channel = fri.get_channel
    fri.get_channel = lambda cid: channel if cid == channel.id else get_channel(cid)
    agent.config['support_dms'] = True
    agent.member = AsyncMock(return_value=SimpleNamespace(id=20))
    def message(text):
        mid = max(rows, default=discord.utils.time_snowflake(discord.utils.utcnow()))+1
        item = Mock(spec=discord.Message, id=mid, content=text, channel=channel, guild=None,
                    author=SimpleNamespace(id=20, display_name='member 20', bot=False), webhook_id=None, mentions=[],
                    reference=None, attachments=[], embeds=[], edited_at=None, reply=AsyncMock())
        rows[mid] = item
        return item
    return channel, message
