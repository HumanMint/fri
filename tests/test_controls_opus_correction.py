import asyncio
import json
import sqlite3
import time

import pytest
from state_world import FRI, GUILD, USER, make
from test_state_controls_evidence import add, audience, public, read, reset_epochs, scope  # noqa: F401

from fri.kernel.epochs import Stale
from fri.state.controls_evidence import recheck_recent_controls
from fri.state.errors import ContextUnavailable
from fri.state.facade import State


@pytest.mark.parametrize('reason', ['edit', 'withdrawal', 'revision'])
def test_invalid_receipts_are_omitted_without_refill(tmp_path, monkeypatch, reason):
    from fri.state import controls_evidence
    digests = []
    digest = controls_evidence.receipt_digest
    def capture(value):
        if isinstance(value, dict) and 'action' in value:
            digests.append(value['at'])
        return digest(value)
    monkeypatch.setattr(controls_evidence, 'receipt_digest', capture)
    controller, client, store = make(tmp_path)
    for i in range(1, 5):
        add(store, str(i), age=i, action='pause')
    with store.connection() as db:
        if reason == 'edit':
            db.execute('INSERT INTO chat_message_fences(guild_id,message_id,at,deleted) VALUES (?,?,?,0)',
                       (GUILD, '10001', time.time()))
        elif reason == 'withdrawal':
            db.execute('INSERT INTO chat_turn_withdrawals VALUES (?,?,?,?)', (GUILD, USER, '10001', time.time()))
        else:
            payload = json.loads(db.execute('SELECT payload FROM gene_controls WHERE id=?', ('1',)).fetchone()[0])
            payload['revision'] = 0
            db.execute('UPDATE gene_controls SET payload=? WHERE id=?', (json.dumps(payload), '1'))
            db.execute('INSERT INTO chat_revisions VALUES (?,?)', (USER, 1))
    wire = client.post('/controls/recent', headers={'Authorization': 'Bearer ' + FRI}, json=scope().model_dump())
    assert wire.status_code == 200 and len(wire.json()['receipts']) == 3
    invalid_at = wire.json()['receipts'][0]['at']
    ev = read(controller, scope())
    assert [key.identifier for key in ev.receipt_keys] == ['2', '3']
    assert invalid_at not in digests
    assert ev.correctable.value is False


def test_invalid_latest_play_is_false_without_older_fallback(tmp_path):
    controller, client, store = make(tmp_path)
    add(store, '1', age=2)
    add(store, '2', age=1)
    with store.connection() as db:
        db.execute('INSERT INTO chat_turn_withdrawals VALUES (?,?,?,?)', (GUILD, USER, '10002', time.time()))
    response = client.post('/controls/recent', headers={'Authorization': 'Bearer ' + FRI}, json=scope().model_dump())
    assert response.status_code == 200 and response.json()['correctable'] is True
    ev = read(controller, scope())
    assert ev.correctable.value is False
    assert [k.identifier for k in ev.receipt_keys] == ['1']
    recheck_recent_controls(store, ev.receipt_keys, ev.eligibility_key, lambda _: True, public, lambda *_: True)
    with store.connection() as db:
        db.execute('DELETE FROM chat_turn_withdrawals WHERE message_id=?', ('10002',))
    with pytest.raises(Stale):
        recheck_recent_controls(store, ev.receipt_keys, ev.eligibility_key, lambda _: True, public, lambda *_: True)


def test_worker_sqlite_error_becomes_unavailable(tmp_path, monkeypatch):
    from fri.state import facade
    controller, _, _ = make(tmp_path)
    def fail(*args):
        raise sqlite3.OperationalError('synthetic private detail')
    monkeypatch.setattr(facade, 'selection', fail)
    with pytest.raises(ContextUnavailable) as caught:
        read(controller, scope())
    assert 'synthetic private detail' not in str(caught.value)


def test_missing_selected_row_is_stale(tmp_path, monkeypatch):
    from fri.state.control_store import Controls
    controller, _, store = make(tmp_path)
    add(store, '1', action='pause')
    original = Controls.recent_rows
    def remove_after_selection(self, *args):
        rows = original(self, *args)
        with store.connection() as db:
            db.execute('DELETE FROM gene_controls WHERE id=?', ('1',))
        return rows
    monkeypatch.setattr(Controls, 'recent_rows', remove_after_selection)
    with pytest.raises(Stale):
        read(controller, scope())


def test_queued_source_and_cancellation_remain_distinct(tmp_path, monkeypatch):
    from fri.state import facade
    controller, _, store = make(tmp_path)
    add(store, '1')
    ev = read(controller, scope())
    with pytest.raises(Stale):
        recheck_recent_controls(store, ev.receipt_keys, ev.eligibility_key, lambda _: True, public,
                                lambda *_: True, held_messages=['10001'])
    async def cancelled(*args, **kwargs):
        raise asyncio.CancelledError()
    monkeypatch.setattr(facade, 'run_in_threadpool', cancelled)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(State(controller).controls.recent_evidence(scope(), audience(scope()), public, lambda _: True))


def test_withdrawal_during_selection_is_stale(tmp_path, monkeypatch):
    from fri.state.control_store import Controls
    controller, _, store = make(tmp_path)
    add(store, '1', action='pause')
    original = Controls.recent_rows
    def withdraw_after_selection(self, *args):
        rows = original(self, *args)
        with store.connection() as db:
            db.execute('INSERT INTO chat_turn_withdrawals VALUES (?,?,?,?)', (GUILD, USER, '10001', time.time()))
        return rows
    monkeypatch.setattr(Controls, 'recent_rows', withdraw_after_selection)
    with pytest.raises(Stale):
        read(controller, scope())


def test_new_play_during_selection_is_stale(tmp_path, monkeypatch):
    from fri.state.control_store import Controls
    controller, _, store = make(tmp_path)
    original = Controls.recent_rows
    def insert_after_selection(self, *args):
        rows = original(self, *args)
        add(store, '1')
        return rows
    monkeypatch.setattr(Controls, 'recent_rows', insert_after_selection)
    with pytest.raises(Stale):
        read(controller, scope())
