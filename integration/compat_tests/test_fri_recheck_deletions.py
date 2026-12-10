"""A recheck that finds a message deleted withdraws what was saved from it."""
import asyncio
from types import SimpleNamespace

import pytest

from compat_tests.panel_helpers import batch
from compat_tests.test_fri_learning import learning  # noqa: F401
from compat_tests.test_fri_looking import read_harness
from compat_tests.test_fri_saved_withdrawal import SAVED, SAVED_CAPABILITY
from fri.fri_actions import Actions
from fri.fri_agent import Agent
from fri.fri_turn_withdrawal import SOURCES

TRANCE = 'I love trance'


def taken(monkeypatch):
    found, original = [], Agent.unsend

    def unsend(self, channel, ids, saved_in=None):
        found.append((channel, sorted(int(i) for i in ids), saved_in))
        return original(self, channel, ids, saved_in)

    monkeypatch.setattr(Agent, 'unsend', unsend)
    return found


def noted(store, message_id):
    source = {'kind': 'discord_message', 'id': message_id, 'user_id': '11', 'channel_id': '1', 'guild_id': '123',
              'display_name': 'member'}
    store.save_chat('123', 'public:1', '11', 0, TRANCE, 'okay', 'model', 'high', source=source, provenance=[],
                    notes=[{'category': 'music', 'evidence': TRANCE}])
    with store.connection() as db:
        db.execute('DELETE FROM chat_turns')


def notes(store):
    return [note['evidence'] for note in store.chat_context('123', 'public:1', '11')['personal_memory']['notes']]


def test_the_repro_a_learning_pass_that_finds_a_message_deleted_takes_back_the_note_saved_from_it(
        learning, monkeypatch):  # noqa: F811
    async def scenario():
        agent, store, (first, second), finishes, asked, signing = batch(learning, monkeypatch)
        capabilities = frozenset((await agent.fri.api('GET', '/fri/contract'))['capabilities'])
        if not {SAVED_CAPABILITY, SOURCES} <= capabilities:
            pytest.skip('needs saved-withdrawal capability')
        agent.fri.capabilities = capabilities
        noted(store, first)
        assert notes(store) == [TRANCE]
        channel, api, sent = agent.fri.get_channel(1), agent.fri.api, []

        async def calling(method, path, payload=None):
            if path == SAVED:
                sent.append(payload)
            return await api(method, path, payload)

        agent.fri.api = calling
        signing.append(lambda: channel.rows.remove(next(row for row in channel.rows if str(row.id) == first)))
        await agent.learn()
        while agent.saved_turns.tasks:
            await asyncio.gather(*list(agent.saved_turns.tasks))
        assert [[r['id'] for r in data['messages']] for data in asked] == [[second]]
        assert [r['id'] for r in finishes[-1]['records']] == [second] and not finishes[-1]['error']
        assert [(p['guild_id'], p['message_ids'], p.get('deleted')) for p in sent] == [('123', [first], True)]
        assert notes(store) == []
    asyncio.run(scenario())


@pytest.mark.parametrize('change', ['deleted', 'none'])
def test_a_reads_recheck_takes_back_only_a_post_discord_says_is_deleted(monkeypatch, tmp_path, change):
    async def scenario():
        found = taken(monkeypatch)
        fri, agent, channel, rows, post = read_harness(monkeypatch, tmp_path)
        plan = post('my plan for friday', age=90)
        post('nice', user=50, age=30)
        actions = Actions(agent, 20, 999, False)
        actions.event = SimpleNamespace(id=1, channel=SimpleNamespace(id=999))
        try:
            await actions.execute({'kind': 'read_recent', 'channel_id': '1', 'window': 'recent'})
            if change != 'none':
                del rows[plan.id]
            assert await actions.reads_unchanged() is (change == 'none')
            assert found == ([(1, [plan.id], 123)] if change == 'deleted' else [])
            if change == 'none':
                channel.fetch_message.assert_not_awaited()
        finally:
            await fri.close()
    asyncio.run(scenario())
