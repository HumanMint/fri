"""The /fri menu, pressed through on the real views and the bundled controller, with made-up data."""

import asyncio
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock

import discord
import httpx
import pytest

from fri import fri_memory_panel, fri_panel
from fri.state.api import create_app
from fri.state.config import Settings

OWNER, MEMBER, GUILD, WORKSHOP = 10, 20, 1, 3
SOL, TERRA, ASTRA = 'gpt-6.2-sol', 'gpt-6.1-terra', 'gpt-6.3-astra'


class Menu:
    """One person's menu: press a button or pick from a menu by what it says, and read what shows."""

    def __init__(self, tmp_path, monkeypatch, user):
        token = 'x' * 40
        app = create_app(Settings(tmp_path / 'menu.sqlite3', str(GUILD), str(OWNER), 'r' + token, 'w' + token, 'd' + token,
                                  workshop_channel_id=str(WORKSHOP), fri_token='f' + token, worker=True))
        self.store, self.user, self.asked, self.over = app.state.store, user, [], {}
        self.store.update_chat_models([SOL, TERRA, ASTRA])
        client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://local',
                                   headers={'Authorization': 'Bearer f' + token})

        async def api(method, path, payload=None):
            self.asked.append(path)
            if path in self.over:
                return self.over[path]
            response = await client.request(method, path, json=payload)
            assert response.status_code == 200, (path, response.text)
            return response.json()

        async def is_owner(user):
            return user.id == OWNER
        agent = NS(member=AsyncMock(return_value=True), revision=AsyncMock(return_value=0), forget=Mock(), erased={}, forgotten={},
                   allowed=lambda channel: True, summaries_rechecked=True, channel_withdrawals=NS(generation=0),
                   saved_turns=NS(closed=lambda: False, withholding=lambda: False, marked={}, generation=0))
        self.cog = NS(user=NS(id=99), owner_id=OWNER, guild_id=GUILD, workshop_id=WORKSHOP, api=api, is_owner=is_owner, agent=agent,
                      get_channel=lambda channel: None, capabilities=(), chat=NS(latched=lambda: None))
        self.cog.chat_interaction = lambda interaction, text: fri_memory_panel.show(self.cog, interaction)

        async def reply(cog, interaction, text=None, *, embed=None, view=None, still=None, **_):
            assert still is None or await still()
            view.to_components()  # discord.py refuses a row that is too wide.
            rows = [item.row for item in view.children if item.row is not None]
            assert len(view.children) <= 25 and all(row < 5 for row in rows)
            assert embed is None or len(embed.description) <= 4096
            self.notice, self.card, self.view = text, embed, view
        monkeypatch.setattr(fri_panel, 'reply', reply)
        monkeypatch.setattr(fri_memory_panel, 'discord_source', lambda interaction: NS(model_dump=dict))

    def click(self, guild=GUILD):
        return NS(id=5, guild_id=guild, channel_id=WORKSHOP, user=NS(id=self.user), channel=NS(
            id=WORKSHOP, parent_id=None, permissions_for=lambda member: NS(view_channel=True, read_message_history=True)),
            message=NS(author=self.cog.user, embeds=[], flags=NS(ephemeral=True)),
            response=NS(is_done=lambda: True, send_modal=AsyncMock()), followup=NS(send=AsyncMock()))

    def says(self):
        return [getattr(item, 'label', None) or item.placeholder for item in self.view.children]

    async def press(self, label, value=None, view=None):
        view = view or self.view
        item = next(item for item in view.children if (getattr(item, 'label', None) or item.placeholder).split(':')[0] == label)
        if value is not None:
            item._values = [value]
        click = self.click()
        assert await view.interaction_check(click)
        await item.callback(click)
        return click


@pytest.fixture
def play(tmp_path, monkeypatch):
    monkeypatch.setenv('FRI_OPENAI_KEY_FILE', str(tmp_path / 'key'))

    def run(user, scenario):
        async def started():
            menu = Menu(tmp_path, monkeypatch, user)
            await fri_panel.show_home(menu.cog, menu.click())
            await scenario(menu)
        asyncio.run(started())
    return run


@pytest.mark.parametrize('user,settings', [(OWNER, ['Owner settings']), (MEMBER, [])])
def test_home_offers_only_what_is_for_you(play, user, settings):
    async def scenario(menu):
        assert sorted(menu.says()) == sorted(['Chat with Fri', 'My memory', 'Requests', 'Close', *settings])
        await menu.press('Requests')
        click = await menu.press('New request')
        assert click.response.send_modal.await_args.args[0].title == 'New request'
        await menu.press('Home')
        assert menu.card.title == 'Fri'
    play(user, scenario)


def test_my_memory_asks_before_forgetting_chats_and_leads_back(play):
    async def scenario(menu):
        await menu.press('My memory')
        assert menu.says()[-3:] == ['Forget my chats', 'Home', 'Close']
        await menu.press('Forget my chats')
        await menu.press('Keep them')
        assert menu.card.title == 'My memory' and '/chat/clear' not in menu.asked
        await menu.press('Forget my chats')
        assert '/chat/clear' not in menu.asked
        await menu.press('Yes, forget them')
        assert menu.asked.count('/chat/clear') == 1 and menu.card.title == 'Fri' and 'cleared our saved chats' in menu.notice
    play(MEMBER, scenario)


def test_my_memory_from_a_dm_has_no_ways_into_the_menu(play):
    async def scenario(menu):
        click = menu.click(guild=None)
        await fri_memory_panel.show(menu.cog, click)
        assert menu.card.title == 'My memory' and menu.says() == []
    play(MEMBER, scenario)


@pytest.mark.parametrize('label,yes,path', [('Remove note', 'Yes, remove it', '/chat/memory/notes/1'),
                                            ('Clear summary', 'Yes, clear it', '/chat/memory/summary')])
def test_nothing_in_my_memory_goes_before_the_yes(play, label, yes, path):
    async def scenario(menu):
        note = {'id': 1, 'category': 'games', 'evidence': 'I like made-up chess', 'scope': 'private:3', 'expires_at': 2e9}
        state = {'enabled': True, 'revision': 0, 'entries': [note], 'summary': {'text': 'made-up talk', 'refreshed': 1, 'expires_at': 2e9}}
        menu.over = {'/chat/memory/notes': state, path: state, '/social/tasks/list': {'items': []}, '/chat/turn/check': {},
                     '/chat/context': {'member_summary': {'text': 'made-up talk', 'provenance': []}}}
        await menu.press('My memory')
        await menu.press('Change a note', '1')
        await menu.press(label)
        assert menu.says() == [yes, 'Keep it'] and path not in menu.asked
        await menu.press('Keep it')
        assert menu.card.title == 'My memory' and path not in menu.asked
        await menu.press('Change a note', '1')
        await menu.press(label)
        await menu.press(yes)
        assert menu.asked.count(path) == 1
    play(MEMBER, scenario)


def test_each_model_menu_sets_only_its_own_thing_also_from_an_old_menu(play):
    async def scenario(menu):
        def stored():
            state = menu.store.status()
            return state['model_provider'], state['claude_chat_model'], state['chat_model'], state['chat_effort']
        await menu.press('Owner settings')
        await menu.press('Model settings')
        old = menu.view
        assert stored() == ('claude', '', SOL, 'high')
        await menu.press('Model', 'claude-sonnet-5-6')
        assert stored() == ('claude', 'claude-sonnet-5-6', SOL, 'high')
        await menu.press('Backup')
        await menu.press('OpenAI model', TERRA)
        assert menu.card.title == 'Backup' and stored() == ('claude', 'claude-sonnet-5-6', TERRA, 'high')
        await menu.press('Thinking', 'low', view=old)  # Opened while the OpenAI model was another one.
        assert stored() == ('claude', 'claude-sonnet-5-6', TERRA, 'low')
        await menu.press('Who answers', 'chatgpt', view=old)
        assert stored() == ('chatgpt', 'claude-sonnet-5-6', TERRA, 'low')
        await menu.press('Model', ASTRA)
        await menu.press('Backup')
        await menu.press('Claude model', 'automatic')
        assert menu.card.title == 'Backup' and stored() == ('chatgpt', '', ASTRA, 'low')
        for title in ('Model settings', 'Owner settings'):
            await menu.press('Back')
            assert menu.card.title == title
    play(OWNER, scenario)


def test_the_yes_forgets_the_fact_its_question_showed(play):
    async def scenario(menu):
        for body in ('made-up dice night', 'made-up card night'):
            await menu.cog.api('POST', '/memory', {**fri_panel.actor(menu.click()), 'body': body, 'source_url': ''})
        await menu.press('Owner settings')
        await menu.press('Server facts')
        facts = menu.view
        ids = {option.label: option.value for option in next(i for i in facts.children if hasattr(i, 'options')).options}
        await menu.press('Forget a fact', ids['made-up dice night'])
        question = menu.view
        assert menu.card.description == 'made-up dice night'
        await menu.press('Forget a fact', ids['made-up card night'], view=facts)  # Another pick on the list, still open.
        await menu.press('Yes, forget it', view=question)
        assert f"/memory/{ids['made-up dice night']}/forget" in menu.asked
        assert f"/memory/{ids['made-up card night']}/forget" not in menu.asked
    play(OWNER, scenario)


def test_a_failed_press_keeps_the_card_it_was_made_on():
    async def run():
        shown, click = AsyncMock(), NS(message=NS(flags=NS(ephemeral=True), embeds=[discord.Embed(title='Server facts')]))
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(fri_panel, 'reply', shown)
            await fri_panel.ScopedView(NS(), 20).on_error(click, RuntimeError('made up'), None)
        assert shown.await_args.kwargs['embed'].title == 'Server facts' and 'did not complete' in shown.await_args.args[2]
    asyncio.run(run())


@pytest.mark.parametrize('user', [OWNER, MEMBER])
def test_requests_speak_plainly_and_only_the_owner_decides(play, user):
    async def scenario(menu):
        job = menu.store.request(str(GUILD), str(MEMBER), 'made-up', '', 'a made-up dice command. ' * 100)
        await menu.press('Requests')
        [option] = next(item for item in menu.view.children if hasattr(item, 'options')).options
        assert option.description == 'waiting for a yes' and len(option.label) <= 100
        await menu.press('See a request', job['id'])
        owner = user == OWNER
        assert menu.card.title == 'Waiting for a yes' and job['id'] not in menu.card.description
        assert ('Say no' in menu.says()) is owner and 'Build it' not in menu.says()
        await menu.press('Next page')
        assert ('Build it' in menu.says()) is owner
        await menu.press('Back')
        assert menu.card.title == 'Requests'
    play(user, scenario)
