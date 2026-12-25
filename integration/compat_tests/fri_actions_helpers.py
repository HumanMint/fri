import datetime as dt
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import discord

from compat_tests.test_fri_agent import setup_agent as setup_agent
from compat_tests.test_fri_runtime import configured
from fri.fri_agent import Agent


def harness(monkeypatch, tmp_path):
    fri = configured(monkeypatch)
    fri.data = tmp_path
    agent = fri.agent = Agent(fri)
    agent.config['enabled'] = True
    agent.state.update(channels=['1', '2', '3', '456'], history_channels=['1', '2'], started=time.time()-3600)
    agent.dedicated = 3
    agent.member = AsyncMock(return_value=SimpleNamespace(id=10))
    # As the controller answers: removed_at_discord 0, they never erased or removed a note. Without it, Fri can't tell and
    # leaves their posts out of what it reads (fri #337's round 1).
    agent.profile = AsyncMock(return_value={'enabled': True, 'revision': 0, 'summary': '', 'removed_at_discord': 0})
    reads = []
    ids = iter(range(1, 10**6))
    def message(user=20, text='I love trance', bot=False, age=60):
        at = dt.datetime.fromtimestamp(time.time()-age, dt.timezone.utc)
        return SimpleNamespace(id=discord.utils.time_snowflake(at)+next(ids), edited_at=None,
            author=SimpleNamespace(id=user, bot=bot, display_name='friend'),
            webhook_id=None, content=text, jump_url='https://discord.com/channels/123/1/100', created_at=at)
    rows = [message(), message(bot=True, text='Old bot personality'), message(user=30, text='opted out')]
    async def history(**kwargs):
        reads.append(kwargs)
        for row in rows[:kwargs['limit']]:
            if row.created_at > kwargs['after']:
                yield row
    # One server whose REST copies (fresh access checks) match the cache unless a test changes them.
    guild = SimpleNamespace(id=123, fetch_roles=AsyncMock(return_value=[]))
    channels = {i: SimpleNamespace(id=i, name='channel-'+str(i), guild=guild,
        nsfw=False, parent_id=None, history=history, permissions_for=lambda _: SimpleNamespace(
            view_channel=True, read_message_history=True)) for i in (1, 2, 3, 456)}
    guild.fetch_channel = AsyncMock(side_effect=lambda cid: channels[cid])
    fri.get_channel = lambda cid: channels.get(cid)
    return fri, agent, channels, reads
