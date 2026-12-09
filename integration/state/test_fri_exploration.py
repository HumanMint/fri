"""Legacy exploration state remains readable and erasable after archive execution is retired."""

import pytest

from fri.state.fri_agent_store import AgentStore
from fri.state.store import Store
from state.test_fri_learning import learning as learning


@pytest.mark.parametrize('enabled', [True, False])
def test_legacy_claim_is_interrupted_and_config_survives_unrelated_updates(learning, enabled):  # noqa: F811
    clock, store, settings, scheduler = learning
    with store.connection() as db:
        config = scheduler.get(db, 'config')
        config.update(exploration_enabled=enabled, exploration_days=456)
        scheduler.put(db, 'config', config)
        scheduler.put(db, 'learning_claim', {'id': 'legacy', 'mode': 'explore', 'at': clock[0], 'limit': 25})
        scheduler.put(db, 'budget', {'day': 0, 'used': 25})
        scheduler.put(db, 'next_learning', clock[0] + 100)
    scheduler = AgentStore(Store(settings.db), settings)
    assert 'exploration_enabled' not in scheduler.state()['config']
    assert 'exploration_days' not in scheduler.state()['config']
    with pytest.raises(ValueError):
        scheduler.update({'exploration_enabled': False}, 1, '10')
    with pytest.raises(ValueError, match='exploration'):
        scheduler.withdrawn('legacy', [])
    with pytest.raises(ValueError, match='exploration'):
        scheduler.finish('legacy', [], {}, 0, None, True, {})
    assert scheduler.claim() is None
    report = scheduler.reports()[0]
    assert report['id'] == 'legacy' and 'interrupted' in report['body']
    with store.connection() as db:
        assert scheduler.get(db, 'budget')['used'] == 25
        assert scheduler.get(db, 'learning_claim') is None
    scheduler.update({'history_batch': 20}, 1, '10')
    with store.connection() as db:
        saved = scheduler.get(db, 'config')
        assert saved['exploration_enabled'] is enabled and saved['exploration_days'] == 456
    scheduler.delivered('legacy')
    clock[0] += 101
    claim = scheduler.claim()
    assert claim['mode'] == 'history' and claim['limit'] == 20


def test_legacy_notes_remain_scoped_and_are_erased(learning):  # noqa: F811
    clock, store, _, scheduler = learning
    with store.connection() as db:
        db.execute('INSERT INTO fri_explore_notes VALUES (?,?,?,?,?,?,?,?)',
                   ('1', '11', '123', 'games', 'Minecraft', 'played minecraft', clock[0]-1, clock[0]))
    assert scheduler.context('1', '11')['historical_topics'][0]['evidence'] == 'played minecraft'
    assert not scheduler.context('1', '12')['historical_topics']
    assert not scheduler.context('2', '11')['historical_topics']
    assert not scheduler.context('1', '11', guild='other')['historical_topics']
    assert not store.chat_context('123', 'public:1', '11')['personal_memory']['notes']
    assert not scheduler.context('1', '11')['summary']
    store.personal_control('11', 'disable')
    assert not scheduler.context('1', '11')['historical_topics']
    with store.connection() as db:
        assert not db.execute('SELECT 1 FROM fri_explore_notes').fetchone()
