"""Races around answering an edited message again (sol-loop round 1 of fri #126, S1 to S3)."""
import asyncio
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from compat_tests.mention_helpers import environment
from compat_tests.test_fri_unsend import no_debounce
from fri.fri_agent import Agent
from fri.fri_chat import ChatResult

MARKER = 'synthetic-withdrawn-private-126'


# Round 2 (fri #126 at 5633b9f): a stale first refetch, and more version checks.


@pytest.mark.parametrize('kind', ['member', 'gene_error', 'fri'])
def test_row_version_checks_accept_semantic_copies_and_reject_replacement(kind):
    async def scenario():
        agent = Agent(SimpleNamespace(guild_id=123, get_channel=lambda _: SimpleNamespace(parent_id=None),
                                      api=AsyncMock(return_value={'ok': True})))
        agent.profile = AsyncMock(return_value={'enabled': True, 'revision': 0})
        row = {'id': '100', 'user_id': '20', 'name': kind, 'text': MARKER, 'at': time.time(),
               'revision': 0, 'gene_error': kind == 'gene_error'}
        if kind == 'fri':
            row.update(fri=True, provenance=[{'user_id': '20', 'revision': 0}])
        agent.recent[1].append(row)
        captured = dict(row)
        if kind == 'gene_error':
            captured['text'] = 'a Gene error occurred'
        assert await agent.unwithdrawn(1, [captured])
        replacement = {**row, 'at': row['at']+1, 'text': 'safe'}
        agent.recent[1].clear()
        agent.recent[1].append(replacement)
        assert not await agent.unwithdrawn(1, [captured])
    asyncio.run(scenario())


def test_replacement_during_unwithdrawn_profile_reads_is_rejected():
    async def scenario():
        agent = Agent(SimpleNamespace(guild_id=123, get_channel=lambda _: SimpleNamespace(parent_id=None),
                                      api=AsyncMock(return_value={'ok': True})))
        row = {'id': '100', 'user_id': '20', 'text': MARKER, 'at': time.time(),
               'revision': 0, 'gene_error': False}
        agent.recent[1].append(row)
        async def profile(*_, **__):
            agent.recent[1].clear()
            agent.recent[1].append({**row, 'at': row['at']+1, 'text': 'safe'})
            return {'ok': True}
        agent.fri.api = AsyncMock(side_effect=profile)
        assert not await agent.unwithdrawn(1, [dict(row)])
    asyncio.run(scenario())


@pytest.mark.parametrize('bare_media', [False, True])
def test_read_baseline_refuses_edit_before_receive_starts(monkeypatch, tmp_path, bare_media):
    async def scenario():
        from compat_tests.mention_helpers import attachment
        from fri.fri import Fri
        fri, agent, _, _, channel, message, _, _ = environment(monkeypatch, tmp_path, channel_id=1)
        fri.data = tmp_path
        no_debounce(monkeypatch)
        event = message('' if bare_media else 'fri explain ' + MARKER,
                        attachments=[attachment(1)] if bare_media else [])
        read = time.time()-1
        agent.withdraw(event)  # Fetch began before this edit; receive has not started yet.
        requested = []
        async def respond(text, context, ready):
            await ready()
            requested.append(text)
            return ChatResult(status='completed', reply='okay')
        fri.chat = SimpleNamespace(respond=respond)
        fri.chat_once = Fri.chat_once.__get__(fri)
        try:
            await agent.handle(event, read=read)
            assert not any(r['id'] == str(event.id) for r in agent.recent[1])
            assert not requested
        finally:
            await fri.close()
    asyncio.run(scenario())


from compat_tests.test_fri_learning import learning as learning  # noqa: E402,F401
from compat_tests.test_fri_lurker_reactions import chat as chat  # noqa: E402,F401
from compat_tests.test_fri_lurker_reactions import model as lurker_model  # noqa: E402
from compat_tests.test_fri_lurker_reactions import settled  # noqa: E402


def test_meme_signin_cannot_revalidate_same_id_replacement(chat, monkeypatch):
    async def scenario():
        h = chat
        analyze = lurker_model(h, monkeypatch)
        line = await h.bit()
        await h.say(101, 30, 'lol')
        async def headers():
            old = next(r for r in h.agent.recent[3] if r['id'] == '94')
            h.agent.recent[3].remove(old)
            h.agent.recent[3].append({**old, 'at': old['at']+0.25})  # Same words still mean a different version.
            return {}
        h.fri.chat.headers = headers
        await h.say(102, 31, 'lmao')
        await settled(h)
        analyze.assert_not_awaited()
        line.add_reaction.assert_not_awaited()
    asyncio.run(scenario())
