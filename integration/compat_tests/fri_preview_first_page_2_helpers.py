from types import SimpleNamespace
from unittest.mock import AsyncMock

import discord


def recorder(fri):
    recorded, record = [], fri.record_turn

    async def recording(result, sent=None, **kwargs):
        recorded.append(result)
        return await record(result, sent, **kwargs)
    fri.record_turn = recording
    return recorded


def image(erasing, retry=False):
    """An image whose own check reads (Gene's context, say), while `erasing` runs: on its first check, or on its
    second, after Discord refused the upload."""
    calls = []

    async def current():
        calls.append(True)
        if len(calls) == (2 if retry else 1):
            erasing()
        return True
    return SimpleNamespace(guard=SimpleNamespace(current=current), attribution=lambda: 'via a test', body=b'png',
                           filename='a.png')


def rejecting(target):
    """Discord refuses the first upload (400); what's sent after is kept."""
    first = []

    async def reply(*args, **kwargs):
        if not first:
            first.append(True)
            raise discord.HTTPException(SimpleNamespace(status=400, reason='Bad Request'), 'too big')
        return SimpleNamespace(id=1, content=args[0] if args else '', edit=AsyncMock())
    target.reply = AsyncMock(side_effect=reply)
