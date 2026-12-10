"""Exercise the real Discord iterator, controller API, and persisted learning scheduler offline."""

from dataclasses import replace

import pytest

from fri.state.config import Settings
from fri.state.fri_agent_store import AgentStore, snowflake_floor
from fri.state.store import Store


@pytest.fixture
def learning(tmp_path, monkeypatch):
    clock = [1792450800.0]
    monkeypatch.setattr('fri.state.fri_agent_store.time.time', lambda: clock[0])
    settings = Settings(tmp_path/'learning.db', '123', '10', 'runtime-'+'x'*32,
        'worker-'+'x'*32, 'deploy-'+'x'*32, workshop_channel_id='456',
        fri_token='fri-'+'x'*32, agent_channels='1,2', agent_history_channels='1,2', agent_role_id='90')
    store = Store(settings.db)
    store.update_chat_models(['gpt-6-luna', 'gpt-6.2-sol'])
    agent = AgentStore(store, settings)
    agent.update({'enabled': True}, 0, 'owner')
    return clock, store, settings, agent


def value(store, key):
    with store.connection() as db:
        return AgentStore.get(db, key)


def test_legacy_cursor_resumes_from_enablement_and_failed_summary_retries_same_slice(learning):
    clock, store, settings, scheduler = learning
    started = clock[0]-7200
    original = {'1': {'before': '100', 'done_at': clock[0]-3600}}
    settings = replace(settings, agent_history_channels='1')
    scheduler = AgentStore(store, settings)
    with store.connection() as db:
        scheduler.put(db, 'started', started)
        scheduler.put(db, 'cursors', original)
    claim = scheduler.claim()
    assert claim['mode'] == 'recent' and claim['before'] is None
    assert claim['after_id'] == str(int(snowflake_floor(started))-1)
    # This arrived during the original scan, before the old channel was marked done.
    source_id = str(int(snowflake_floor(started+600))+1)
    records = [{'id': source_id, 'user_id': '11', 'role_id': '90', 'revision': 0,
                'text': 'I love trance', 'at': started+600}]
    result = {'summary': 'Music chat', 'notes': [
        {'source_id': source_id, 'category': 'music', 'evidence': 'I love trance'}]}
    scheduler.finish(claim['id'], records, result, 1, source_id, True, {},
        error='Summary failed', newest_id=source_id)
    assert value(store, 'cursors') == original
    assert not store.chat_context('123', 'public:1', '11')['personal_memory']['notes']
    assert value(store, 'budget')['used'] == 30
    clock[0] += 1800
    assert scheduler.claim() is None  # Pending owner report still blocks learning.
    scheduler.delivered(claim['id'])
    restarted = AgentStore(Store(settings.db), settings)
    retry = restarted.claim()
    assert retry['after_id'] == claim['after_id']
    with pytest.raises(ValueError, match='cursor'):
        restarted.finish(retry['id'], [], {}, 1, source_id, True, {}, newest_id=retry['until_id'])
    assert value(store, 'cursors') == original
    saved = restarted.finish(retry['id'], records, result, 1, source_id, False, {}, newest_id=source_id)
    assert saved['saved'] == 1
    assert value(store, 'budget')['used'] == 31
    assert value(store, 'cursors')['1']['after_id'] == str(int(retry['until_id'])-1)


def test_owner_schedule_change_or_pause_takes_precedence_over_window(learning):
    _, _, _, scheduler = learning
    scheduler.start_learning_window(30, 24, 1, 'maintainer:codex')
    scheduler.update({'learning_first_minutes': 60}, 2, '10')
    assert scheduler.state()['learning_schedule'] == {'minutes': 60, 'window': None}
    scheduler.start_learning_window(30, 24, 3, 'maintainer:codex')
    scheduler.update({'learning_enabled': False}, 4, '10')
    assert scheduler.claim() is None
    with pytest.raises(ValueError, match='Enable learning'):
        scheduler.start_learning_window(30, 24, 5, 'maintainer:codex')


INTERRUPTED = {'blocked': 'The previous pass was interrupted. Its report is pending; its allowance remains reserved.'}


