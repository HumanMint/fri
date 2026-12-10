"""Release patch notes: splitting, preview, DM/channel send idempotency, pinning, and drafting."""

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import discord
import pytest

from fri import fri_patch_notes as notes


class FakeChannel:
    def __init__(self, id=777, name='fri-chat', fail_pin=None):
        self.id, self.name, self.type = id, name, discord.ChannelType.text
        self.sent, self.pinned_ids, self.fail_pin, self._next = [], set(), fail_pin, 1000

    async def send(self, content, **kwargs):
        self._next += 1
        msg = SimpleNamespace(id=self._next, content=content, kwargs=kwargs, pinned=False)
        self.sent.append(msg)
        return msg

    async def fetch_message(self, mid):
        for msg in self.sent:
            if msg.id == mid:
                async def do_pin(reason=''):
                    if self.fail_pin:
                        raise self.fail_pin
                    msg.pinned = True
                    self.pinned_ids.add(msg.id)
                msg.pin = AsyncMock(side_effect=do_pin)
                return msg
        raise discord.NotFound(SimpleNamespace(status=404, reason='Not Found'), 'gone')


def fake_client(monkeypatch, room):
    class Client:
        def __init__(self, **kwargs):
            self.user = SimpleNamespace(id=99)

        async def login(self, token):
            pass

        async def fetch_user(self, uid):
            return SimpleNamespace(create_dm=AsyncMock(return_value=room))

        async def fetch_guild(self, gid):
            return SimpleNamespace(id=gid, fetch_channels=AsyncMock(return_value=[room]))

        async def close(self):
            pass

    monkeypatch.setattr(notes.discord, 'Client', Client)


def test_parts_packs_paragraphs_and_refuses_empty_or_oversized():
    assert notes.parts('first\n\nsecond') == ['first\n\nsecond']
    two = notes.parts('a'*1200 + '\n\n' + 'b'*1200)
    assert len(two) == 2
    with pytest.raises(notes.NotesRefused):
        notes.parts('   ')
    with pytest.raises(notes.NotesRefused):
        notes.parts('🙂'*1001)
    with pytest.raises(notes.NotesRefused):
        notes.parts('\n\n'.join(['a'*1500]*5))
    with pytest.raises(notes.NotesRefused):
        notes.summary_only('summary\n<!-- changelog -->\nmore')


def test_dm_send_is_idempotent_and_refuses_changed_notes(tmp_path, monkeypatch):
    room = FakeChannel(id=555)
    fake_client(monkeypatch, room)
    body = 'p1\n\np2'
    asyncio.run(notes.send('0.7.0', body, token='t', owner_id=10, data=tmp_path))
    assert len(room.sent) == 1 and room.sent[0].kwargs['suppress_embeds'] is True
    # Rerun sends nothing twice.
    asyncio.run(notes.send('0.7.0', body, token='t', owner_id=10, data=tmp_path))
    assert len(room.sent) == 1
    with pytest.raises(notes.NotesRefused):
        asyncio.run(notes.send('0.7.0', 'different text', token='t', owner_id=10, data=tmp_path))


def test_channel_send_appends_release_link_and_pins_and_recovers_pin_failure(tmp_path, monkeypatch):
    err = discord.Forbidden(SimpleNamespace(status=403, reason='Forbidden'), 'no pin')
    room = FakeChannel(id=777, name='fri-chat', fail_pin=err)
    fake_client(monkeypatch, room)
    with pytest.raises(notes.PinFailed):
        asyncio.run(notes.send('0.8.0', 'new stuff', token='t', owner_id=10, data=tmp_path,
                               guild_id=123, channel='fri-chat'))
    assert len(room.sent) == 1 and 'releases/tag/v0.8.0' in room.sent[0].content
    assert not room.pinned_ids
    # Rerun after fixing permissions pins without reposting.
    room.fail_pin = None
    asyncio.run(notes.pin_posted('0.8.0', token='t', data=tmp_path, guild_id=123, channel='fri-chat'))
    assert len(room.sent) == 1 and room.pinned_ids == {room.sent[0].id}
    record = json.loads((tmp_path/'patch-notes-server.json').read_text())
    assert record['versions']['0.8.0']['pinned'] == str(room.sent[0].id)


def test_load_refuses_corrupt_record(tmp_path):
    bad = tmp_path/'patch-notes.json'
    bad.write_text('{broken')
    with pytest.raises(notes.NotesRefused):
        notes.load(bad)
    bad.write_text(json.dumps({'versions': {'1.0.0': {'parts': [{'message_id': '1', 'channel_id': '2'}]}}}))
    with pytest.raises(notes.NotesRefused):
        notes.load(bad)


def test_draft_and_drafted_validation(monkeypatch):
    monkeypatch.setattr('fri.fri_agent_model.analyze', AsyncMock(
        return_value=({'notes': 'fri 0.9.0 is live.'}, {'input': 1}, 'completed')))
    text, _, status = asyncio.run(notes.draft('0.9.0', 'fixed a thing', chat=None, model='m', effort='low'))
    assert notes.drafted(text, status) == 'fri 0.9.0 is live.'
    with pytest.raises(notes.SendFailed):
        notes.drafted('', 'failed')
    with pytest.raises(notes.NotesRefused):
        notes.drafted('a'*1200 + '\n\n' + 'b'*1200, 'completed')
