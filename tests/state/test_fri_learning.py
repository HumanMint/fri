"""Exercise the real Discord iterator, controller API, and persisted learning scheduler offline."""

import datetime as dt
from dataclasses import replace
from types import SimpleNamespace

import discord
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


class HistoryChannel(discord.abc.Messageable):
    """Use discord.py's pagination/boundary logic against an offline Discord HTTP fixture."""

    def __init__(self):
        self.id, self.guild = 1, SimpleNamespace(id=123)
        self.rows, self.reads = [], []
        self._state = SimpleNamespace(http=SimpleNamespace(logs_from=self.logs),
            create_message=lambda channel, data: data['message'])

    async def _get_channel(self):
        return self

    async def logs(self, channel, limit, before=None, after=None, around=None):
        self.reads.append({'limit': limit, 'before': before, 'after': after})
        rows = [row for row in self.rows if (before is None or row.id < int(before))
                and (after is None or row.id > int(after))]
        rows = sorted(rows, key=lambda row: row.id, reverse=after is None)[:limit]
        return [{'id': str(row.id), 'message': row} for row in sorted(rows, key=lambda row: row.id, reverse=True)]

    def add(self, at, user=11, bot=False, text='I love trance'):
        row = SimpleNamespace(id=int(snowflake_floor(at))+1,
            author=SimpleNamespace(id=user, bot=bot), webhook_id=None, content=text,
            created_at=dt.datetime.fromtimestamp(at, dt.timezone.utc))
        self.rows.append(row)
        return row.id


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


def test_full_day_schedule_paces_budget_survives_restart_and_expires(learning):
    clock, store, settings, scheduler = learning
    original_config = scheduler.state()['config']
    started = clock[0]-12*3600
    cursors = {c: {'before': '100', 'done_at': started+100,
        'after_id': snowflake_floor(started)} for c in ('1', '2')}
    with store.connection() as db:
        scheduler.put(db, 'started', started)
        scheduler.put(db, 'budget', {'day': 0, 'used': 120})
        scheduler.put(db, 'cursors', cursors)
    until = clock[0]+86400
    state = scheduler.start_learning_window(30, 24, 1, 'maintainer:codex')
    assert state['version'] == 2 and state['started'] == started
    assert state['config'] == original_config and value(store, 'cursors') == cursors
    assert value(store, 'budget') == {'day': 0, 'used': 120}
    assert state['learning_schedule']['window']['until'] == until
    with pytest.raises(ValueError, match='fresh preview'):
        scheduler.start_learning_window(30, 24, 1, 'maintainer:codex')
    counts = {0: 120, 1: 0}
    for index in range(48):
        scheduler = AgentStore(Store(settings.db), settings)
        claim = scheduler.claim()
        assert claim and 0 < claim['limit'] <= 30
        assert claim['channel_id'] == ('1' if index % 2 == 0 else '2')
        assert scheduler.state()['next_learning'] == clock[0]+1800
        counts[claim['budget_day']] += claim['limit']
        assert counts[claim['budget_day']] <= 360
        low = str(int(claim['after_id'])+1)
        high = str(int(claim['after_id'])+claim['limit'])
        # A mistaken done=True cannot skip unseen messages after a full batch.
        scheduler.finish(claim['id'], [], {}, claim['limit'], low, True, {}, newest_id=high)
        assert value(store, 'cursors')[claim['channel_id']]['after_id'] == high
        scheduler.delivered(claim['id'])
        clock[0] += 1800
    assert clock[0] == until
    assert scheduler.state()['learning_schedule'] == {'minutes': 360, 'window': None}
    assert scheduler.claim()
    assert scheduler.state()['next_learning'] == until+360*60
    with store.connection() as db:
        audit = db.execute('SELECT actor,action FROM audit WHERE action="fri_learning_window"').fetchall()
        assert len(audit) == 1 and audit[0]['actor'] == 'maintainer:codex'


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


def test_window_expiry_does_not_leave_a_long_temporary_deadline(learning):
    clock, store, _, scheduler = learning
    with store.connection() as db:
        scheduler.put(db, 'started', clock[0]-2*86400)
    scheduler.update({'learning_later_minutes': 60}, 1, '10')
    scheduler.start_learning_window(360, 1, 2, 'maintainer:codex')
    claim = scheduler.claim()
    scheduler.finish(claim['id'], [], {}, 0, None, True, {})
    scheduler.delivered(claim['id'])
    clock[0] += 3600
    assert scheduler.state()['learning_schedule'] == {'minutes': 60, 'window': None}
    assert scheduler.claim()  # Expiry cannot leave a five-hour stale delay.
    assert scheduler.state()['next_learning'] == clock[0]+3600


def test_old_claim_refund_cannot_credit_another_budget_day(learning):
    _, store, _, scheduler = learning
    claim = scheduler.claim()
    with store.connection() as db:
        scheduler.put(db, 'budget', {'day': 1, 'used': 40})
    scheduler.finish(claim['id'], [], {}, 0, None, True, {})
    assert value(store, 'budget') == {'day': 1, 'used': 40}


INTERRUPTED = {'blocked': 'The previous pass was interrupted. Its report is pending; its allowance remains reserved.'}


@pytest.mark.parametrize('manual', [True, False], ids=['owner-requested', 'automatic'])
def test_a_claim_made_while_the_clock_ran_fast_is_interrupted_once_it_is_corrected(learning, manual):
    """gene #185: the clock runs two hours fast, a pass is claimed, and the clock is corrected. The claim's derived
    deadlines (five minutes for an owner-requested pass, the cadence for the next) were set from the fast clock, so
    claim() returned the cooldown, or nothing, before it reached the check that interrupts a claim dated far ahead,
    for two hours. It's interrupted at once, and those deadlines come back by the same step."""
    clock, store, settings, agent = learning
    start = clock[0]
    clock[0] = start+7200
    claim = agent.claim(manual=True)
    cooldown, cadence = value(store, 'manual_learning_after')-claim['at'], value(store, 'next_learning')-claim['at']
    clock[0] = start  # Corrected.
    assert agent.claim(manual=manual) == (INTERRUPTED if manual else None)
    assert value(store, 'learning_claim') is None
    with store.connection() as db:
        assert db.execute('SELECT 1 FROM agent_reports WHERE id=?', (claim['id'],)).fetchone()
    assert value(store, 'manual_learning_after') == start+cooldown
    assert value(store, 'next_learning') == start+cadence


def test_a_claim_inside_its_ten_minutes_keeps_the_cooldown_and_cadence(learning):
    """Guard: a pass claimed now, and one a small clock step ahead, keeps its deadlines and reads as before."""
    clock, store, settings, agent = learning
    claim = agent.claim(manual=True)
    deadlines = value(store, 'manual_learning_after'), value(store, 'next_learning')
    clock[0] -= 30
    assert agent.claim(manual=True) == {'blocked': 'An owner-requested pass can run at most once every five minutes.'}
    assert agent.claim() is None
    assert (value(store, 'manual_learning_after'), value(store, 'next_learning')) == deadlines
    assert value(store, 'learning_claim')['id'] == claim['id']
