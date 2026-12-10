"""While the withdrawal queue is closed, a scheduled learning or exploration pass asks for no batch, and fri health says
why; a pass, however it stops, leaves no watch behind (fri #335)."""

import asyncio
from unittest.mock import AsyncMock

import pytest

from compat_tests.panel_helpers import batch
from compat_tests.test_fri_learning import dm_owner, learning  # noqa: F401 (the fixture)
from fri.fri_turn_withdrawal import CLOSED_RECORD, SavedTurns


def closed(agent, tmp_path):
    """The withdrawal queue's record unreadable: every saved context held back (see SavedTurns.fail_closed)."""
    agent.fri.data = tmp_path
    (tmp_path/'withdrawals.json').write_text('{"pending": {')
    agent.saved_turns = SavedTurns(agent)
    assert agent.saved_turns.closed()


def test_a_scheduled_pass_asks_for_no_batch_while_the_withdrawal_queue_is_closed(learning, monkeypatch,  # noqa: F811
                                                                                tmp_path):
    """fri #335: with the queue's record unreadable, each scheduled pass still claimed a batch, reserving more of the
    channel each time, read it and stopped at its first model request (see Agent.retracted), its cursor kept. Now none
    is asked for while it's closed; once it reopens, the next pass runs as before."""
    async def scenario():
        agent, store, (first, second), finishes, asked, signing = batch(learning, monkeypatch)
        api, paths = agent.fri.api, []

        async def calls(method, path, payload=None):
            paths.append(path)
            return await api(method, path, payload)

        agent.fri.api = calls
        closed(agent, tmp_path)
        await agent.learn()
        await agent.learn()
        assert '/agent/learning/claim' not in paths and finishes == [] and asked == [] and not agent.passes
        agent.saved_turns.closed_until = 0  # Over, as it is after its horizon or by hand (see docs/operations.md).
        (tmp_path/CLOSED_RECORD).unlink()
        await agent.learn()
        assert paths.count('/agent/learning/claim') == 1
        assert [record['id'] for record in finishes[-1]['records']] == [first, second] and not finishes[-1]['error']

    asyncio.run(scenario())


def test_fri_health_says_learning_waits_while_the_queue_is_closed(learning, monkeypatch, tmp_path):  # noqa: F811
    """The owner's fri health names the pause beside the held-back line, once a pass was skipped for it."""
    from fri.fri_watch import Watch

    async def scenario():
        agent, *_ = batch(learning, monkeypatch)
        closed(agent, tmp_path)
        fri = agent.fri
        fri.agent, fri.guild_id, fri.owner_id = agent, 123, 10
        fri.get_guild, fri.is_ready = (lambda _: None), (lambda: True)
        fri.owner_reviews = fri.health = None
        fri.watching = None
        watch = Watch(fri)
        watch.probe = AsyncMock(return_value='unreachable')
        before = await watch.report()
        assert 'learning' not in next(line for line in before.splitlines() if 'saved context' in line)
        await agent.learn()
        after = await watch.report()
        line = next(line for line in after.splitlines() if 'saved context' in line)
        assert 'learning passes wait until then' in line

    asyncio.run(scenario())


def without_learning_withdrawals(agent):
    """A controller that doesn't say which messages it knows were withdrawn (before learning-withdrawals), as Fri
    learned at its start and as its contract says when read again. Returns the paths Fri asks for."""
    agent.fri.capabilities = agent.fri.capabilities - {'learning-withdrawals'}
    api, paths = agent.fri.api, []

    async def older(method, path, payload=None):
        paths.append(path)
        result = await api(method, path, payload)
        if path == '/fri/contract':
            return {**result, 'capabilities': [c for c in result['capabilities'] if c != 'learning-withdrawals']}
        return result

    agent.fri.api = older
    return paths














def test_a_learning_pass_cancelled_while_reading_leaves_no_watch(learning, monkeypatch):  # noqa: F811
    """fri #335: a pass stopped by anything but its own failures (a cancellation here) skipped its watch's removal, and
    the traceback kept it registered."""
    async def scenario():
        agent, *_ = batch(learning, monkeypatch)
        channel = agent.fri.get_channel(1)

        async def cancelled(*args, **kwargs):
            raise asyncio.CancelledError

        channel._state.http.logs_from = cancelled
        with pytest.raises(asyncio.CancelledError) as stopped:
            await agent.learn()
        assert stopped.value.__traceback__ is not None and not agent.passes

    asyncio.run(scenario())




def test_the_owners_learning_run_is_refused_with_why_while_the_queue_is_closed(monkeypatch, tmp_path):
    """Their own run asked Gene for a batch that the pass then couldn't send. It's refused before it asks, saying why."""
    from compat_tests.fri_actions_helpers import harness
    from fri.fri_actions import Actions

    async def scenario():
        fri, agent, _, _ = harness(monkeypatch, tmp_path)
        closed(agent, tmp_path)
        overview = {'history_channels': [], 'reports': [], 'summaries': [], 'historical_notes': []}
        fri.api = AsyncMock(side_effect=lambda method, path, payload=None: overview if path.endswith('/overview') else {})
        try:
            result = await Actions(agent, 10, 999, False).execute({'kind': 'run_learning', 'channel_id': ''})
            assert 'withdrawals record' in result.get('blocked', '')
            assert not [c for c in fri.api.await_args_list if c.args[1] == '/agent/learning/request']
        finally:
            await fri.close()

    asyncio.run(scenario())


@pytest.mark.parametrize('why', [['capacity'], ['unreadable'], ['capacity', 'unreadable'], None],
                         ids=['capacity', 'unreadable', 'both', 'an older fri'])
def test_the_owners_learning_run_says_why_saved_context_is_held_back(monkeypatch, tmp_path, why):
    """fri #361: with saved context held back because more withdrawals were queued than Fri keeps, the owner's own run
    paused rightly, but said a withdrawals record couldn't be read. It gives the reasons fri health gives, as far as
    they're known (none for a deadline an older Fri wrote), and still asks for no batch."""
    import json
    import time

    from compat_tests.fri_actions_helpers import harness
    from fri.fri_actions import Actions

    async def scenario():
        fri, agent, _, _ = harness(monkeypatch, tmp_path)
        fri.api = AsyncMock(return_value={})
        agent.fri.data = tmp_path
        marker = {'closed_until': time.time()+86400, **({'why': why} if why is not None else {})}
        (tmp_path/CLOSED_RECORD).write_text(json.dumps(marker))
        agent.saved_turns = SavedTurns(agent)
        assert agent.saved_turns.closed()
        try:
            blocked = (await Actions(agent, 10, 999, False).execute({'kind': 'run_learning', 'channel_id': ''}))['blocked']
            unreadable = "couldn't be read" in blocked or 'could not be read' in blocked
            assert unreadable is ('unreadable' in (why or ()))
            assert ('more withdrawals were queued' in blocked) is ('capacity' in (why or ()))
            assert 'Learning is paused' in blocked and 'fri health' in blocked
            assert not [c for c in fri.api.await_args_list if c.args[1] == '/agent/learning/request']
        finally:
            await fri.close()

    asyncio.run(scenario())
