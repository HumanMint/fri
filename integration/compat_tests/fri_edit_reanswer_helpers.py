import copy
from types import SimpleNamespace
from unittest.mock import AsyncMock

import discord

MARKER = 'synthetic-private-marker'  # Synthetic words the edit took back.


def model(fri, tmp_path, respond):
    """Fri's own model call, with only the model replaced: `respond(text, context, ready)` runs its last checks."""
    from fri.fri import Fri
    fri.data = tmp_path
    fri.flush_usage = AsyncMock()
    async def signed_in(text, context, ready=None):
        return await respond(text, context, ready)
    async def call(text, context):
        return await Fri.chat_once(fri, text, context)
    fri.chat = SimpleNamespace(respond=signed_in)
    fri.chat_once = AsyncMock(side_effect=call)


async def edit(fri, rows, item, text):
    current = copy.copy(item)
    current.content = text
    current.edited_at = discord.utils.utcnow()
    current.reply = AsyncMock(return_value=SimpleNamespace(id=item.id+100, content='okay', edit=AsyncMock()))
    rows[item.id] = current
    await fri.on_raw_message_edit(SimpleNamespace(channel_id=item.channel.id, message=current))
    return current
