import datetime as dt
from types import MethodType, SimpleNamespace
from unittest.mock import AsyncMock

import discord

from compat_tests.test_fri_looking_fences import model, picture
from compat_tests.test_fri_member_profiles import GENERAL, world
from fri.fri import Fri


def snowflake(bound):
    return discord.utils.time_snowflake(bound) if isinstance(bound, dt.datetime) else bound.id


def read_world(monkeypatch, tmp_path, captions, *, images=False):
    """#general holds `captions`, oldest first, from member 30; Fri reads it from a DM, then answers."""
    w = world(monkeypatch, tmp_path)
    general, rows = w.channels[GENERAL], {}

    def post(text, age):
        item = w.message(GENERAL, text, user=30, age=age)
        if images:
            item.attachments = [picture(GENERAL, f'{item.id}.png')]
        item.created_at = discord.utils.snowflake_time(item.id)
        item.jump_url = f'https://discord.com/channels/123/{GENERAL}/{item.id}'
        rows[item.id] = item
        return item
    posts = [post(text, 300-10*n) for n, text in enumerate(captions)]
    windows = []

    async def history(*, limit=100, after=None, before=None, oldest_first=None):
        windows.append({'after': after, 'before': before})
        found = [item for item in sorted(rows.values(), key=lambda m: m.id, reverse=not oldest_first)
                 if (after is None or item.id > snowflake(after)) and (before is None or item.id < snowflake(before))]
        for item in found[:limit]:
            yield item

    async def fetch(mid):
        if mid not in rows:
            raise discord.NotFound(SimpleNamespace(status=404, reason='deleted'), 'deleted')
        return rows[mid]
    general.history = history
    general.fetch_message = AsyncMock(side_effect=fetch)
    monkeypatch.setattr('fri.fri_images.load_image', AsyncMock(return_value='data:image/png;base64,AA=='))
    w.fri.chat_once = MethodType(Fri.chat_once, w.fri)
    sent = []
    w.fri.chat = model(sent, GENERAL, 'the third one, obviously')
    return w, posts, rows, sent, post, windows
