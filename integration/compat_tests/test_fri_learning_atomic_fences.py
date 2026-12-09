"""A learning pass's author fence ends on one atomic check of every author (fri #291), and an exploration's planner
request is fenced against its target (fri #292)."""

import asyncio

import pytest

from compat_tests.panel_helpers import batch
from compat_tests.test_fri_learning import dm_owner, learning  # noqa: F401 (the fixture)


def fenced_batch(learning, monkeypatch):  # noqa: F811
    """batch(), on a controller offering the atomic author check, every controller call it makes recorded."""
    agent, store, ids, finishes, asked, signing = batch(learning, monkeypatch)
    agent.fri.capabilities = agent.fri.capabilities | {'author-fence'}
    api, calls = agent.fri.api, []

    async def recording(method, path, payload=None):
        from fri.fri_errors import ControllerRejected
        calls.append(path)
        try:
            return await api(method, path, payload)
        except AssertionError as refused:  # batch()'s client asserts a 200: Gene's 409, as Fri's client raises it.
            if path == '/agent/authors/check':
                raise ControllerRejected(str(refused)) from None
            raise

    agent.fri.api = recording
    return agent, store, ids, finishes, asked, signing, calls


def test_a_learning_pass_never_sends_an_author_who_erased_after_their_own_read(learning, monkeypatch):  # noqa: F811
    """fri #291: the fence read each author's profile concurrently, so member 11's answer could come back, then 11
    erase through Gene while member 14's read was pending, and 11's text still go out on the old answer. Whatever the
    fence reads, its last word before the request is one atomic check of every author it keeps, so an author who
    erased by then is never sent."""
    async def scenario():
        agent, store, (first, second), finishes, asked, signing, calls = fenced_batch(learning, monkeypatch)
        profile, erased = agent.profile.side_effect, []
        signed = []
        signing.append(lambda: signed.append(True))

        def reading(channel, user):
            answer = profile(channel, user)
            if signed and user == 14 and not erased:  # Member 14's read, after 11's came back.
                store.personal_control('11', 'disable')
                erased.append(True)
            return answer
        agent.profile.side_effect = reading
        analyze = __import__('fri.fri_agent', fromlist=['analyze']).analyze

        async def sending(chat, instruction, data, model, effort, schema, **kwargs):
            if erased and any(record['user_id'] == '11' for record in data['messages']):
                raise AssertionError('member 11 was sent after they erased')
            return await analyze(chat, instruction, data, model, effort, schema, **kwargs)
        monkeypatch.setattr('fri.fri_agent.analyze', sending)
        await agent.learn()
        assert finishes and asked

    asyncio.run(scenario())


def test_a_learning_batch_with_nothing_moved_checks_its_authors_in_one_call(learning, monkeypatch):  # noqa: F811
    """fri #291: with nothing moved, the fence is one atomic check of every author, not a read per author, and the
    request is the same."""
    async def scenario():
        agent, store, (first, second), finishes, asked, signing, calls = fenced_batch(learning, monkeypatch)
        signed = []
        signing.append(lambda: signed.append(len(calls)))
        reads = []
        profile = agent.profile.side_effect
        agent.profile.side_effect = lambda channel, user: (reads.append(bool(signed)), profile(channel, user))[1]
        await agent.learn()
        assert [[record['id'] for record in data['messages']] for data in asked] == [[first, second]]
        after = [path.rsplit('/', 1)[-1] if path.startswith('/agent/learning/') else path
                 for path in calls[signed[0]:signed[0]+2]]
        # After the sign-in, what Gene knows was withdrawn (fri #335), then the fence's one call for every author,
        assert after == ['withdrawn', '/agent/authors/check']
        assert True not in reads  # and no profile read after it.

    asyncio.run(scenario())


@pytest.mark.parametrize('moved', ['gene', 'refused throughout'])
def test_a_refused_atomic_check_drops_who_moved_and_checks_again(learning, monkeypatch, moved):  # noqa: F811
    """fri #291: Gene refuses the check without naming anyone. The fence then finds who moved, drops their records and
    checks the rest atomically again: member 11 erased through Gene during the sign-in, so 14's record alone goes. A
    check refused throughout stops the pass, as any failed read does, so nothing is sent and the batch is read
    again."""
    async def scenario():
        agent, store, (first, second), finishes, asked, signing, calls = fenced_batch(learning, monkeypatch)
        if moved == 'gene':
            signing.append(lambda: store.personal_control('11', 'disable'))
        else:
            api = agent.fri.api

            async def refusing(method, path, payload=None):
                if path == '/agent/authors/check':
                    from fri.fri_errors import ControllerRejected
                    calls.append(path)
                    raise ControllerRejected('Someone in that conversation changed their privacy settings.')
                return await api(method, path, payload)
            agent.fri.api = refusing
        await agent.learn()
        if moved == 'gene':
            assert [[record['id'] for record in data['messages']] for data in asked] == [[second]]
            assert calls.count('/agent/authors/check') == 2
        else:
            assert asked == [] and finishes[-1]['error']

    asyncio.run(scenario())
