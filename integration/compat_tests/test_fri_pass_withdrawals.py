"""A learning or exploration pass never sends a message deleted or edited while it holds it (fri #325): its summary
request drops the record, and its planner the historical topic that came from it. When Fri can't tell, the pass stops
and keeps its progress."""

import asyncio
import datetime as dt
from types import SimpleNamespace

import pytest

from compat_tests.panel_helpers import batch
from compat_tests.test_fri_learning import (
    learning,  # noqa: F401 (the fixture)
)
from fri.fri_errors import UNREACHABLE, ControllerUnavailable
from fri.fri_turn_withdrawal import SavedTurns


def edited(message_id, user):
    """Discord's edit of a member's message, as on_raw_message_edit hands it to the agent."""
    return SimpleNamespace(id=message_id, author=SimpleNamespace(id=user, bot=False), content='never mind',
                           edited_at=dt.datetime.now(dt.timezone.utc), channel=SimpleNamespace(id=1))


@pytest.mark.parametrize('when', ['while the history is read', 'during the sign-in'])
@pytest.mark.parametrize('change', ['deleted', 'edited'])
def test_a_learning_pass_never_sends_a_message_taken_back_while_it_holds_it(learning, monkeypatch, when,  # noqa: F811
                                                                             change):
    """Member 11's message is deleted or edited while the pass holds it: while Discord answers the history request, or
    while the summary request signs in. The request carried its words anyway, and Gene refused the result only at the
    finish. It's dropped right before the request, from the finish too; member 14's goes, and the pass completes."""
    async def scenario():
        agent, store, (first, second), finishes, asked, signing = batch(learning, monkeypatch)

        def take_back():
            if change == 'deleted':
                agent.unsend(1, [int(first)])  # Discord's delete, as on_raw_message_delete hands it over.
            else:
                agent.edit(1, edited(int(first), 11))

        if when == 'during the sign-in':
            signing.append(take_back)
        else:
            channel = agent.fri.get_channel(1)
            logs = channel._state.http.logs_from

            async def reading(*args, **kwargs):
                rows = await logs(*args, **kwargs)
                take_back()  # Before the rows reach Fri.
                return rows

            channel._state.http.logs_from = reading
        await agent.learn()
        assert [[record['id'] for record in data['messages']] for data in asked] == [[second]]
        assert [record['id'] for record in finishes[-1]['records']] == [second] and not finishes[-1]['error']
        assert not agent.passes  # Nothing kept once it's done.

    asyncio.run(scenario())


@pytest.mark.parametrize('change', ['deleted', 'edited'])
def test_a_learning_pass_reads_what_it_holds_again_before_it_sends_it(learning, monkeypatch, change):  # noqa: F811
    """fri #335 item 1, the issue's first repro: member 11's message is deleted or edited in Discord while the summary
    request signs in, and its gateway event never reaches Fri. Main's protection depended on Fri seeing it, so the
    captured words went. Signed in, the pass reads the batch's history again: a message that's gone, or reads otherwise
    now, is dropped before anything is sent, from the finish too; member 14's goes, and the pass completes."""
    async def scenario():
        agent, store, (first, second), finishes, asked, signing = batch(learning, monkeypatch)
        channel = agent.fri.get_channel(1)

        def unseen():  # Discord's history only: no event reaches the agent.
            row = next(row for row in channel.rows if str(row.id) == first)
            if change == 'deleted':
                channel.rows.remove(row)
            else:
                row.content = 'never mind'

        signing.append(unseen)
        await agent.learn()
        assert [[record['id'] for record in data['messages']] for data in asked] == [[second]]
        assert [record['id'] for record in finishes[-1]['records']] == [second] and not finishes[-1]['error']

    asyncio.run(scenario())


@pytest.mark.parametrize('change', ['deleted', 'edited'])
def test_a_learning_pass_never_sends_what_only_gene_knows_was_withdrawn(learning, monkeypatch, change):  # noqa: F811
    """fri #335 item 1, the issue's second repro: member 11's message is withdrawn by its ID through Gene alone while
    the summary request signs in (another process of Fri's heard of it), and Discord still shows it here. Gene refused
    what the pass learned from it only at the finish, after the model had it. Right before the request, Gene says which
    of the messages the pass holds it knows were withdrawn, and those are dropped."""
    async def scenario():
        agent, store, (first, second), finishes, asked, signing = batch(learning, monkeypatch)
        signing.append(lambda: store.withdraw_saved('123', [first], deleted=change == 'deleted'))
        await agent.learn()
        assert [[record['id'] for record in data['messages']] for data in asked] == [[second]]
        assert [record['id'] for record in finishes[-1]['records']] == [second] and not finishes[-1]['error']

    asyncio.run(scenario())


def test_a_learning_pass_holds_back_where_gene_cant_say_what_was_withdrawn(learning, monkeypatch):  # noqa: F811
    """A controller that stopped saying which messages it knows were withdrawn after the batch was claimed (rolled back
    under the pass): nothing is sent, and the pass stops as a failed read does, keeping its progress, so its batch is
    read again (fri #335). One that doesn't say before the claim gets none asked for (see test_fri_pass_pause)."""
    async def scenario():
        agent, store, (first, second), finishes, asked, signing = batch(learning, monkeypatch)
        api = agent.fri.api
        async def unavailable(method, path, payload=None):
            if path.endswith('/withdrawn'):
                raise ControllerUnavailable(UNREACHABLE)
            return await api(method, path, payload)
        signing.append(lambda: setattr(agent.fri, 'api', unavailable))
        await agent.learn()
        assert asked == [] and 'learning pass could not complete' in finishes[-1]['error']

    asyncio.run(scenario())


@pytest.mark.parametrize('answer', [lambda first: [None], lambda first: [{'id': first}], lambda first: [True],
                                    lambda first: ['1'], lambda first: [int(first)], lambda first: [first, None]],
                         ids=['null', 'an object', 'a boolean', 'an ID it was not asked about', 'a number',
                              'one good, one null'])
def test_a_learning_pass_sends_nothing_on_a_withdrawn_list_it_cant_trust(learning, monkeypatch, answer):  # noqa: F811
    """fri #346 item 1, the issue's repro: member 11's message is withdrawn through Gene alone while the summary request
    signs in, and Gene's answer names it as null. Fri read that as "None", matching nothing, and sent both records. An
    object, a boolean, an ID it wasn't asked about or a number went the same way. Only the IDs it asked about, as
    strings, count; anything else is a failed check: nothing is sent, and the pass keeps its progress."""
    async def scenario():
        agent, store, (first, second), finishes, asked, signing = batch(learning, monkeypatch)
        signing.append(lambda: store.withdraw_saved('123', [first], deleted=True))
        api, said = agent.fri.api, answer(first)

        async def answering(method, path, payload=None):
            result = await api(method, path, payload)
            return {'withdrawn': said} if path.endswith('/withdrawn') else result

        agent.fri.api = answering
        await agent.learn()
        assert asked == [] and 'learning pass could not complete' in finishes[-1]['error']

    asyncio.run(scenario())


@pytest.mark.parametrize('why', ['the withdrawal record is found unreadable', 'too much was taken back to keep'])
def test_a_learning_pass_that_cant_tell_stops_and_keeps_its_progress(learning, monkeypatch, tmp_path, why):  # noqa: F811
    """When Fri can't tell what was taken back, nothing is sent and the pass stops as a failed one does, so its batch
    is read again: the withdrawal queue's record is found unreadable once the pass is under way (one closed before it
    asks for its batch asks for none, see test_fri_pass_pause), or more was deleted meanwhile than a pass keeps."""
    import fri.fri_agent as fri_agent

    async def scenario():
        agent, store, (first, second), finishes, asked, signing = batch(learning, monkeypatch)
        if why == 'the withdrawal record is found unreadable':
            def unreadable():
                agent.fri.data = tmp_path
                (tmp_path/'withdrawals.json').write_text('{"pending": {')
                agent.saved_turns = SavedTurns(agent)
                assert agent.saved_turns.closed()

            signing.append(unreadable)
        else:
            monkeypatch.setattr(fri_agent, 'PASS_WATCH', 2, raising=False)
            signing.append(lambda: agent.unsend(7, [101, 102, 103]))  # Anyone's, anywhere.
        await agent.learn()
        assert asked == [] and finishes[-1]['error'] and not agent.passes

    asyncio.run(scenario())
