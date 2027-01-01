"""The panel's screens about coding, on the real controller, in each state coding can be in."""

import asyncio
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi.testclient import TestClient
from state.conftest import LIVE, proposal, release, request

from compat_tests.shared_helpers import headers
from fri import fri_panel
from fri.state.api import create_app
from fri.state.config import Settings

NOW = "ok, building it. i'll dm you when it's ready to check."


@pytest.fixture
def play(tmp_path, monkeypatch):
    """Runs a scenario(store, cog, event, said) with coding 'none', 'off', 'waiting' or 'on'; returns the shown texts."""
    said = []

    async def reply(cog, interaction, text='', *, embed=None, view=None, **_):
        said.append(SimpleNamespace(text=text or embed.description, view=view))

    def run(coding, scenario):
        client = TestClient(create_app(Settings(
            Path(tmp_path/'api.sqlite3'), 'guild', '10', 'runtime-'+'x'*32, 'worker-'+'x'*32, 'deploy-'+'x'*32,
            workshop_channel_id='456', fri_token='fri-'+'x'*32, worker=coding != 'none')))
        store = client.app.state.store
        store.bootstrap(LIVE)
        store.set_paused(coding == 'off', '10')
        release(store, LIVE, hold='1.3.0' if coding == 'waiting' else '')

        async def api(method, path, body=None):
            response = client.request(method, path, json=body, headers=headers('fri'))
            assert response.status_code == 200, response.text
            return response.json()
        cog = SimpleNamespace(api=api, owner_id=10, is_owner=AsyncMock(return_value=True), chat=SimpleNamespace(latched=lambda: None))
        event = SimpleNamespace(guild_id='guild', channel_id=456, id=1, user=SimpleNamespace(id=10), message=None,
                                channel=SimpleNamespace(parent_id=None))
        asyncio.run(scenario(store, cog, event, said))
        return [entry.text for entry in said]
    monkeypatch.setattr(fri_panel, 'reply', reply)
    monkeypatch.setattr(fri_panel, 'defer_panel', AsyncMock())
    monkeypatch.setattr(fri_panel, 'authorized', AsyncMock(return_value=True))
    return run


def button(view, label):
    return next(child for child in view.children if getattr(child, 'label', '') == label)


async def choose(view, value, event):
    select = next(child for child in view.children if hasattr(child, 'options'))
    select._values = [value]
    await select.callback(event)


@pytest.mark.parametrize('coding,on', [
    ('none', '**Coding can’t start yet.**'), ('waiting', '**Coding is on**, as soon as the update that’s running is done.'),
    ('on', '**Coding is on.** i fix bugs by myself')])
def test_one_switch_says_what_is_true_and_does_what_it_says(play, coding, on):
    async def scenario(store, cog, event, said):
        await fri_panel.show_settings(cog, event)
        for label, paused in (('Turn coding off', True), ('Turn coding on', False)):
            assert [item.label for item in said[-1].view.children if 'coding' in item.label] == [label]
            await button(said[-1].view, label).callback(event)
            assert store.status()['paused'] is paused
    first, off, again = play(coding, scenario)
    assert first == again and first.startswith(on)
    assert off.startswith('**Coding can’t start yet.**' if coding == 'none' else '**Coding is off.** i won’t start anything new')


@pytest.mark.parametrize('coding,text', [
    ('none', 'saved. a maintainer will build it, and going live still needs your yes.'),
    ('off', "saved. coding is off, so i'll start when you turn it on."), ('on', NOW),
    ('waiting', "ok. an update is going out, so i'll start right after. i'll dm you when it's ready to check.")])
def test_a_request_is_built_only_after_the_owners_tap(play, coding, text):
    async def scenario(store, cog, event, said):
        job = store.request('guild', '10', 'message', '', 'Add a coin flip for the server')
        await fri_panel.show_requests(cog, event)
        await choose(said[-1].view, job['id'], event)
        assert store.get(job['id'])['state'] == 'awaiting_owner'
        await button(said[-1].view, 'Build it').callback(event)
        assert store.get(job['id'])['state'] == 'queued'
    _, opened, answer = play(coding, scenario)
    assert 'nothing gets built until you say yes.' in opened and answer == text


def test_approving_a_change_asks_once_and_names_exactly_that_change(play):
    async def scenario(store, cog, event, said):
        request(store)
        job = store.claim(LIVE)
        change = proposal(job)
        store.finish_build(job['id'], job['lease'], change)
        await fri_panel.show_requests(cog, event)
        await choose(said[-1].view, job['id'], event)
        assert change['sha'] not in said[-1].text
        await button(said[-1].view, 'Approve').callback(event)
        assert store.get(job['id'])['state'] == 'review' and change['sha'] in said[-1].text
        await button(said[-1].view, 'Yes, approve it').callback(event)
        assert store.get(job['id'])['approved_sha'] == change['sha']
    _, _, question, answer = play('on', scenario)
    assert 'built by Claude Opus 5.6, thinking: high' in question and answer == 'approved. a maintainer will release it.'


def test_a_saved_fact_goes_only_after_the_yes_and_the_list_is_fresh(play):
    async def scenario(store, cog, event, said):
        modal = fri_panel.InputModal(cog, event, 'memory')
        modal.value = SimpleNamespace(value='Music is welcome in the lounge.')
        await modal.on_submit(event)
        [row] = store.memories('guild')
        await choose(said[-1].view, row['id'], event)
        assert store.memories('guild') == [row] and said[-1].text == row['body']
        await button(said[-1].view, 'Yes, forget it').callback(event)
        assert store.memories('guild') == [] and not [item for item in said[-1].view.children if hasattr(item, 'options')]
    first, _, last = play('on', scenario)
    assert (first, last) == ('saved.', 'forgot it.')
