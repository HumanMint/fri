"""A learning pass sends nothing a member said before their latest memory removal (fri #305), and an exploration's
planner is held to the target's erasures here from before its context was assigned (fri #304)."""

import asyncio
import datetime as dt
import time

import discord
import pytest

from compat_tests.panel_helpers import batch
from compat_tests.test_fri_learning import dm_owner, learning  # noqa: F401 (the fixture)
from fri.state.fri_memory_store import edit, entries


def remove_a_preference(store, user):
    """The member removes one of their saved preferences through Gene, as My memory does: their revision moves, and
    Gene's removal cutoff is now, so what they said before it is kept nowhere."""
    [note] = entries(store, '123', 'public:1', user)['entries']
    now = dt.datetime.fromtimestamp(time.time(), dt.timezone.utc)  # The learning fixture's clock.
    source = {'kind': 'discord_interaction', 'user_id': user, 'display_name': 'friend', 'channel_id': '1',
              'guild_id': '123', 'id': str(discord.utils.time_snowflake(now))}
    edit(store, '123', 'public:1', user, note['id'], 0, source, 'remove')


def saved_preference(store, user):
    store.save_chat('123', 'public:1', user, 0, 'I like trance', 'noted', 'model', 'high',
                    notes=[{'category': 'music', 'evidence': 'I like trance'}])


@pytest.mark.parametrize('moved', ['a removal', 'memory off and on'])
def test_a_learning_pass_never_sends_words_from_before_a_removal_during_its_read(learning, monkeypatch,  # noqa: F811
                                                                                 moved):
    """fri #305: member 11 removes a saved preference through Gene while the pass's history request is out. Their
    message from before that came back with it, was stamped with their revision after the removal, and so passed the
    atomic author check: the summary model got words Gene keeps nowhere now (it refused the derived result only at
    the finish). A record at or before the member's removal cutoff is dropped before the request; member 14's goes.
    fri #321: so is one from before they turned memory off through Gene, and on again, which kept no removal to say
    so (HumanMint/gene#202)."""
    async def scenario():
        agent, store, (first, second), finishes, asked, signing = batch(learning, monkeypatch)
        saved_preference(store, '11')
        channel = agent.fri.get_channel(1)
        logs = channel._state.http.logs_from

        async def reading(*args, **kwargs):
            rows = await logs(*args, **kwargs)
            if not reading.done:  # While the first history request is out; the pass reads it again (fri #335).
                reading.done = True
                if moved == 'a removal':
                    remove_a_preference(store, '11')
                else:
                    store.personal_control('11', 'disable')
                    store.personal_control('11', 'enable')
            return rows
        reading.done = False

        channel._state.http.logs_from = reading
        await agent.learn()
        assert [[record['id'] for record in data['messages']] for data in asked] == [[second]]
        assert [record['id'] for record in finishes[-1]['records']] == [second]

    asyncio.run(scenario())
