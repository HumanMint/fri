from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import discord

from compat_tests.fri_actions_helpers import harness
from compat_tests.test_fri_social import source


async def workflow(monkeypatch, tmp_path, connection, *, private=True, reply=True):
    client, call = connection
    fri, agent, _, _ = harness(monkeypatch, tmp_path)
    fri.api = call
    fri._connection.user = SimpleNamespace(id=99, display_name='Fri', bot=True)
    guild = None if private else SimpleNamespace(id=123, me=fri.user)
    channel = Mock(spec=discord.DMChannel, id=999, history=Mock(return_value=AsyncMock())) if private else SimpleNamespace(
        id=456, guild=guild, permissions_for=lambda _: discord.Permissions.all())
    current = Mock(spec=discord.Message, id=int(source(20, public=not private).id),
        content='fri remind me about that' if private else 'fri help us choose times for that game',
        author=SimpleNamespace(id=10, display_name='Owner', bot=False), guild=guild, channel=channel,
        webhook_id=None, edited_at=None, attachments=[], embeds=[], reference=None,
        reply=AsyncMock(return_value=SimpleNamespace(id=888)))
    target = Mock(spec=discord.Message, id=current.id-(1000 << 22), content='Paddington game tomorrow at seven',
        author=fri.user if private else SimpleNamespace(id=30, display_name='Other member', bot=False),
        guild=guild, channel=channel, webhook_id=None, edited_at=None, attachments=[], embeds=[])
    if reply:
        current.reference = SimpleNamespace(message_id=target.id, channel_id=channel.id)
    channel.fetch_message = AsyncMock(side_effect=lambda mid: target if mid == target.id else current)
    return fri, agent, current, client, target
