"""fri #174: a member's edit or delete takes their saved exchange's old words whenever Fri last carried the message, and
after Fri restarts too.

Against the real controller. Fri withdraws what it saved since it started, as before, and an edit now counts however
long ago a model request carried the message. Anything else edited or deleted where Fri chats, young enough to be
saved still, is asked about by ID, which drops only an exchange that holds it.
"""
import asyncio
import copy
import datetime as dt
import json
import logging
import sqlite3
from types import SimpleNamespace
from unittest.mock import Mock

import discord
import pytest

from compat_tests.test_fri_turn_withdrawal import MARKER, WITHDRAW, saved, settled
from compat_tests.test_fri_turn_withdrawal import world as world
from fri.state.api import create_app
from fri.state.config import Settings

SAVED = '/chat/turn/withdraw/saved'


def asked(w, path=SAVED):
    return [payload for p, payload in w.calls if p == path]


def edited(message, text='current safe caption'):
    current = copy.copy(message)
    current.content, current.edited_at = text, discord.utils.utcnow()
    return current


async def edit(w, message, guild=123, channel=1):
    await w.fri.on_raw_message_edit(SimpleNamespace(channel_id=channel, guild_id=guild, message=message))
    await settled(w)


async def delete(w, *ids, guild=123, channel=1):
    if len(ids) == 1:
        await w.fri.on_raw_message_delete(SimpleNamespace(channel_id=channel, guild_id=guild, message_id=ids[0]))
    else:
        await w.fri.on_raw_bulk_message_delete(SimpleNamespace(channel_id=channel, guild_id=guild, message_ids=set(ids)))
    await settled(w)


def long_after(w):
    """Over an hour since any model request carried what Fri answered, and out of the live view."""
    w.agent.looked.clear()
    w.agent.recent.clear()


def restarted(w):
    long_after(w)
    w.agent.saved_turns.saved.clear()


def test_an_edit_long_after_fri_last_carried_it_takes_the_exchange(monkeypatch, tmp_path):
    async def scenario():
        w = await world(monkeypatch, tmp_path)
        try:
            earlier = w.said('fri explain '+MARKER)
            await w.agent.handle(earlier)
            await w.agent.handle(w.said('fri and lunch?'))
            assert MARKER in saved(w)
            long_after(w)
            await edit(w, edited(earlier))
            assert MARKER not in saved(w) and 'fri and lunch?' in saved(w)
            assert len(asked(w, WITHDRAW)) == 1 and not asked(w)  # Fri saved it this run: its own record names it.
        finally:
            await w.fri.close()
    asyncio.run(scenario())


@pytest.mark.parametrize('how', ['edit', 'delete', 'bulk'])
def test_after_a_restart_it_is_found_by_id(monkeypatch, tmp_path, how):
    async def scenario():
        w = await world(monkeypatch, tmp_path)
        try:
            earlier = w.said('fri explain '+MARKER)
            await w.agent.handle(earlier)
            await w.agent.handle(w.said('fri and lunch?'))
            restarted(w)
            if how == 'edit':
                await edit(w, edited(earlier))
            elif how == 'delete':
                await delete(w, earlier.id)
            else:
                await delete(w, earlier.id, earlier.id+5000)
            assert MARKER not in saved(w) and 'fri and lunch?' in saved(w)
            assert not asked(w, WITHDRAW)
            assert [sorted(p['message_ids']) for p in asked(w)] == [
                sorted({str(earlier.id), *([str(earlier.id+5000)] if how == 'bulk' else [])})]
            assert all(p['guild_id'] == '123' for p in asked(w))
        finally:
            await w.fri.close()
    asyncio.run(scenario())


def test_a_dm_is_asked_about_under_fris_server(monkeypatch, tmp_path):
    async def scenario():
        w = await world(monkeypatch, tmp_path)
        try:
            when = dt.datetime.now(dt.timezone.utc)-dt.timedelta(days=2)
            mid = str(discord.utils.time_snowflake(when))
            source = {'kind': 'discord_message', 'id': mid, 'user_id': '20', 'channel_id': '600', 'guild_id': '123',
                      'display_name': 'friend'}
            w.store.save_chat('123', 'private:600', '20', 0, 'dm about '+MARKER, 'okay', 'model', 'high',
                              source=source, provenance=[])
            dm = SimpleNamespace(id=int(mid), content='changed it', edited_at=discord.utils.utcnow(),
                                 author=SimpleNamespace(id=20, bot=False))
            await edit(w, dm, guild=None, channel=600)
            assert asked(w) == [{'guild_id': '123', 'message_ids': [mid]}]
            assert MARKER not in str(w.store.chat_context('123', 'private:600', '20')['turns'])
        finally:
            await w.fri.close()
    asyncio.run(scenario())


def test_what_fri_couldnt_have_saved_asks_nothing(monkeypatch, tmp_path):
    async def scenario():
        w = await world(monkeypatch, tmp_path)
        elsewhere = SimpleNamespace(id=2, guild=SimpleNamespace(id=123), parent_id=None)
        abroad = SimpleNamespace(id=3, guild=SimpleNamespace(id=456), parent_id=None)
        get_channel = w.fri.get_channel
        w.fri.get_channel = lambda cid: {2: elsewhere, 3: abroad}.get(cid) or get_channel(cid)
        try:
            unrelated = w.said('just chatting')
            restarted(w)
            await edit(w, edited(unrelated), channel=2)  # A channel Fri doesn't chat in.
            await delete(w, unrelated.id, channel=2)
            await edit(w, edited(unrelated), guild=456, channel=3)  # Another server.
            await edit(w, edited(unrelated), guild=456, channel=4)  # One whose channel Fri hasn't cached.
            # An update of one older than any exchange or note the controller keeps (gene #141), repeating an edit made
            # long ago (a pin, say). A fresh edit of it is asked about (fri #358 E1, see tests/test_fresh_edits.py).
            sent = discord.utils.utcnow()-dt.timedelta(days=91)
            old = SimpleNamespace(id=discord.utils.time_snowflake(sent), content='x', edited_at=sent+dt.timedelta(days=1),
                                  author=SimpleNamespace(id=20, bot=False))
            await edit(w, old)
            card = copy.copy(unrelated)  # A link card or embed update: no edit of theirs.
            await edit(w, card)
            await w.fri.on_raw_message_edit(SimpleNamespace(channel_id=1, message=edited(unrelated)))  # Names no server.
            await settled(w)
            assert not asked(w)
            await edit(w, edited(unrelated))  # Where Fri chats: asked, and nothing holds it.
            assert asked(w) == [{'guild_id': '123', 'message_ids': [str(unrelated.id)]}]
            # Its deletion is asked about, whatever its age: a note learned from it may be newer (fri #342).
            await delete(w, old.id)
            assert asked(w)[1:] == [{'guild_id': '123', 'message_ids': [str(old.id)],
                                     'deleted': True}]
        finally:
            await w.fri.close()
    asyncio.run(scenario())


def test_a_bulk_delete_asks_ten_at_a_time(monkeypatch, tmp_path):
    async def scenario():
        w = await world(monkeypatch, tmp_path)
        try:
            first = w.said('one of many')
            await delete(w, *range(first.id, first.id+25))
            assert sorted(len(p['message_ids']) for p in asked(w)) == [5, 10, 10]
        finally:
            await w.fri.close()
    asyncio.run(scenario())



def test_a_bulk_delete_in_process_goes_in_tens_and_only_a_failed_ten_waits(monkeypatch, tmp_path):
    async def scenario():
        w = await world(monkeypatch, tmp_path)
        placed = w.said('fri explain '+MARKER)
        await w.agent.handle(placed)  # One Fri saved this run, among 25 it can't place.
        app = create_app(Settings(w.store.path, '123', '10', *(name+'x'*32 for name in ('runtime-', 'worker-', 'deploy-')),
                                  fri_token='fri-'+'x'*32, workshop_channel_id='456', agent_channels='1'))
        turns, sent = w.agent.saved_turns, []
        real = app.state.withdraw_saved

        def second_fails(body):
            sent.append(list(body.message_ids))
            if len(sent) == 2:
                raise sqlite3.OperationalError('database is locked')
            return real(body)
        monkeypatch.setattr(app.state, 'withdraw_saved', second_fails)
        w.fri.controller = SimpleNamespace(app=app)
        monkeypatch.setattr(turns, 'kick', lambda: None)  # The retry, held back to look first.
        def fenced():
            with w.store.connection() as db:
                return {row[0] for row in db.execute('SELECT message_id FROM chat_message_fences WHERE deleted=1')}
        try:
            unplaced = [placed.id+1000+i for i in range(25)]
            await w.fri.on_raw_bulk_message_delete(
                SimpleNamespace(channel_id=1, guild_id=123, message_ids={placed.id, *unplaced}))
            assert [len(batch) for batch in sent] == [10, 10, 5]
            assert sorted(turns.pending) == sorted(sent[1]) and MARKER not in saved(w)
            assert fenced() >= {*sent[0], *sent[2]} and not fenced() & set(sent[1])
            assert set(json.loads((tmp_path/'withdrawals.json').read_text())['pending']) == set(sent[1])
            assert turns.withheld(map(str, unplaced)) == set(map(str, unplaced))  # All held back meanwhile.
            await turns.drain()
            assert not turns.pending and fenced() >= set(map(str, unplaced))
        finally:
            w.fri.controller = None
            await w.fri.close()
    asyncio.run(scenario())


def test_a_failed_ask_is_logged_without_words(monkeypatch, tmp_path, caplog):
    caplog.set_level(logging.DEBUG)
    async def scenario():
        w = await world(monkeypatch, tmp_path)
        api = w.fri.api
        async def failing(method, path, payload=None):
            if path == SAVED:
                raise TimeoutError()
            return await api(method, path, payload)
        w.fri.api = failing
        try:
            earlier = w.said('fri explain '+MARKER)
            await w.agent.handle(earlier)
            restarted(w)
            await edit(w, edited(earlier))
            later = w.said('fri hi')
            await w.agent.handle(later)
            later.reply.assert_awaited()
            assert any('not dropped' in line and 'TimeoutError' in line for line in caplog.messages)
            assert MARKER not in caplog.text
        finally:
            await w.fri.close()
    asyncio.run(scenario())


@pytest.mark.parametrize('failed', [False, True])
def test_embedded_partial_edit_fences_a_save_in_flight(monkeypatch, tmp_path, failed):
    from compat_tests import test_fri_member_profiles as profiles
    async def scenario():
        w = profiles.world(monkeypatch, tmp_path)
        w.fri.controller = SimpleNamespace(app=w.client.app)
        original, turns = w.fri.api, w.fri.agent.saved_turns
        source = w.message(profiles.GENERAL, 'fri explain '+MARKER)
        async def paused(method, path, payload=None):
            if path == '/chat/turn':
                if failed:
                    turns.kick = lambda: None
                    turns.pending[str(source.id)] = turns.entry(server='123', deleted=False, restored=True)
                    monkeypatch.setattr(w.client.app.state, 'withdraw_turn', Mock(side_effect=OSError('synthetic write failure')))
                partial = SimpleNamespace(id=source.id, author=None, edited_at=discord.utils.utcnow())
                await w.fri.on_raw_message_edit(SimpleNamespace(channel_id=profiles.GENERAL, guild_id=123, message=partial))
                if failed:
                    pending = turns.pending[str(source.id)]
                    assert pending['scope']['user_id'] == '20' and pending['restored'] and pending['revision'] == 0
                else:
                    with w.store.connection() as db:
                        assert db.execute('SELECT count(*) FROM chat_turn_withdrawals WHERE message_id=?',
                                          (str(source.id),)).fetchone()[0] == 1
                    assert str(source.id) not in turns.pending
            return await original(method, path, payload)
        w.fri.api = paused
        try:
            await w.say(profiles.GENERAL, source.content, 'answer', event=source)
            w.fri.api = original
            if failed:
                await turns.drain()
                assert str(source.id) not in turns.pending
            assert MARKER not in str(w.store.chat_context('123', 'public:'+str(profiles.GENERAL), '20')['turns'])
            assert not w.fri.agent.saved_turns.inflight
            first = w.message(profiles.GENERAL, 'fri explain other')
            await w.say(profiles.GENERAL, first.content, 'answer', event=first)
            turns.saved.clear()
            await w.fri.on_raw_message_delete(SimpleNamespace(channel_id=profiles.GENERAL, guild_id=123, message_id=first.id))
            assert 'fri explain other' not in str(w.store.chat_context('123', 'public:'+str(profiles.GENERAL), '20')['turns'])
            assert str(first.id) not in turns.pending
        finally:
            w.fri.controller = None
            await w.fri.close()
    asyncio.run(scenario())
