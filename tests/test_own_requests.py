"""A member's Requests list holds their own requests, however many newer ones others made."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx

from fri import fri_panel
from fri.state.api import create_app
from fri.state.config import Settings


def test_a_members_requests_stay_listed_behind_twenty_newer_ones(monkeypatch, tmp_path):
    token = 'x' * 40
    app = create_app(Settings(tmp_path / 'made-up.sqlite3', '1', '10', 'r' + token, 'w' + token, 'd' + token,
                              workshop_channel_id='3', fri_token='f' + token))
    mine = app.state.store.request('1', '20', 'mine', '', 'a made-up dice command')
    others = [app.state.store.request('1', str(100 + number), f'other-{number}', '', 'a made-up one')['id'] for number in range(20)]
    views = []

    async def run(user):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://local',
                                     headers={'Authorization': 'Bearer f' + token}) as client:
            async def api(method, path, payload=None):
                return (await client.request(method, path, json=payload)).json()

            async def reply(cog, interaction, text=None, *, view=None, **_):
                views.append(view)
            monkeypatch.setattr(fri_panel, 'reply', reply)
            monkeypatch.setattr(fri_panel, 'defer_panel', AsyncMock())
            cog = SimpleNamespace(api=api, owner_id=10, is_owner=AsyncMock(return_value=user == 10))
            await fri_panel.show_requests(cog, SimpleNamespace(guild_id=1, user=SimpleNamespace(id=user)))
        return [option.value for item in getattr(views[-1], 'children', ()) for option in getattr(item, 'options', ())]
    assert asyncio.run(run(20)) == [mine['id']]
    assert sorted(asyncio.run(run(10))) == sorted(others)  # The owner's stays the server's 20 newest.
