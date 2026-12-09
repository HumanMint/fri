from types import SimpleNamespace
from unittest.mock import AsyncMock

import discord

from compat_tests.fence_helpers import direct
from compat_tests.mention_helpers import environment
from compat_tests.panel_helpers import model as respond_with
from compat_tests.test_fri_member_summaries import ASH


def owner_dm(monkeypatch, tmp_path, result, moved, during='lookup', source=None, text='sharper voice please'):
    """The owner's DM to Fri, its reply drawing on member 30's saved words, and member 30 erasing (`moved`: through
    Gene, here, or not at all) during the owner's last membership lookup (dm_closed's, after the model call and talk's
    own fence), or the send itself. `source`: the saved exchange's own message, for one deleted meanwhile."""
    fri, agent, store, _, _, _, _, rows = environment(monkeypatch, tmp_path, channel_id=1)
    channel, message = direct(fri, agent, rows)
    store.save_chat('123', 'private:555', '10', 0, 'what did they say', 'member thirty plays the oud', 'model',
                    'high', provenance=[ASH], **({'source': source} if source else {}))
    answered = []

    async def respond(text, context, ready):
        await ready()
        answered.append(True)
        return result
    respond_with(fri, tmp_path, respond)

    def erase():
        if moved == 'gene':
            store.personal_control('30', 'disable')
        elif moved == 'local':
            agent.forget(30, erased=True)

    async def member(*args, **kwargs):
        if answered and during == 'lookup' and kwargs == {'fresh': True}:  # dm_closed's, past talk's own fence.
            erase()
        return SimpleNamespace(id=10)
    agent.member = AsyncMock(side_effect=member)
    dm = message(text)
    dm.author = SimpleNamespace(id=10, display_name='owner', bot=False)
    sent = SimpleNamespace(id=dm.id+100, content='okay', edit=AsyncMock())

    async def reply(*args, **kwargs):
        if during == 'send':
            erase()
        return sent
    dm.reply = AsyncMock(side_effect=reply)
    dm.sent = sent  # What Discord took, for a later edit.
    return fri, agent, store, dm


def said(dm):
    return str(dm.reply.await_args_list)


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
