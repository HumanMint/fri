import asyncio
import json
import time
from dataclasses import replace

import pytest
from fastapi.testclient import TestClient
from state_world import FRI, make
from test_state_controls_evidence import add, audience, public, read, reset_epochs, scope  # noqa: F401

from fri.state.api import create_app
from fri.state.controls_evidence import recheck_recent_controls
from fri.state.embed import Controller
from fri.state.errors import ContextRefused
from fri.state.facade import State


def test_no_service_credential_matches_route(tmp_path):
    controller, _, _ = make(tmp_path)
    settings = replace(controller.settings, fri_token='')
    app = create_app(settings)
    adapted = Controller(app, settings)
    body = scope()
    wire = TestClient(app).post('/controls/recent', json=body.model_dump(),
                                headers={'Authorization': 'Bearer ' + FRI})
    assert wire.status_code == 401
    with pytest.raises(ContextRefused) as caught:
        read(adapted, body)
    assert (caught.value.status, str(caught.value)) == (401, wire.json()['detail'])


def test_copied_invalid_scope_matches_route(tmp_path):
    controller, client, _ = make(tmp_path)
    original = scope()
    invalid = original.model_copy(update={'conversation_id': 'invalid'})
    wire = client.post('/controls/recent', json=invalid.model_dump(),
                       headers={'Authorization': 'Bearer ' + FRI})
    assert wire.status_code == 422
    with pytest.raises(ContextRefused) as caught:
        asyncio.run(State(controller).controls.recent_evidence(invalid, audience(original), public, lambda _: True))
    assert caught.value.status == 422
    assert caught.value.args[0] == wire.json()['detail']


def test_authoritative_correction_survives_receipt_filter(tmp_path):
    controller, client, store = make(tmp_path)
    add(store, '1', target='556')
    body = scope()
    wire = client.post('/controls/recent', json=body.model_dump(),
                       headers={'Authorization': 'Bearer ' + FRI}).json()
    assert wire['correctable'] is True
    assert [receipt for receipt in wire['receipts'] if receipt['channel_id'] != '556'] == []
    ev = read(controller, body)
    assert ev.correctable.value is True
    recheck_recent_controls(store, (), ev.eligibility_key, lambda _: False, public, lambda *_: True)


def filtered_read(controller, body, allowed):
    return asyncio.run(State(controller).controls.recent_evidence(body, audience(body), public, allowed))


def test_hidden_held_row_and_modern_true(tmp_path):
    controller, _, store = make(tmp_path)
    add(store, '1', target='556', action='pause')
    with store.connection() as db:
        db.execute('INSERT INTO chat_turn_withdrawals VALUES (?,?,?,?)',
                   (scope().guild_id, scope().user_id, '10001', time.time()))
    # A held hidden pause must not suppress an independent visible play.
    add(store, '2')
    ev = filtered_read(controller, scope(), lambda target: target != '556')
    assert len(ev.receipt_keys) == 1 and ev.correctable.value is True


def test_hidden_target_does_not_stale_modern_true(tmp_path):
    controller, _, store = make(tmp_path)
    add(store, '1', target='556')
    ev = filtered_read(controller, scope(), lambda _: False)
    assert not ev.receipt_keys and ev.correctable.value is True
    recheck_recent_controls(store, ev.receipt_keys, ev.eligibility_key, lambda _: False, public, lambda *_: True)


def test_visible_held_and_permission_loss(tmp_path):
    from fri.kernel.epochs import Stale
    controller, _, store = make(tmp_path)
    add(store, '1')
    ev = filtered_read(controller, scope(), lambda _: True)
    with pytest.raises(Stale):
        recheck_recent_controls(store, ev.receipt_keys, ev.eligibility_key, lambda _: False, public, lambda *_: True)
    with store.connection() as db:
        db.execute('INSERT INTO chat_turn_withdrawals VALUES (?,?,?,?)',
                   (scope().guild_id, scope().user_id, '10001', time.time()))
    refreshed = filtered_read(controller, scope(), lambda _: True)
    assert not refreshed.receipts and refreshed.correctable.value is False


def test_redacted_fields_do_not_stale(tmp_path):
    controller, _, store = make(tmp_path)
    add(store, '1', grounded_=False)
    ev = filtered_read(controller, scope(), lambda _: True)
    assert ev.receipts[0].value['argument'] == '[not kept]'
    with store.connection() as db:
        row = db.execute('SELECT payload FROM gene_controls WHERE id=?', ('1',)).fetchone()
        payload = json.loads(row['payload'])
        payload['argument'] = 'other hidden words'
        db.execute('UPDATE gene_controls SET payload=?, result=? WHERE id=?',
                   (json.dumps(payload), json.dumps({'output': 'other hidden output'}), '1'))
    recheck_recent_controls(store, ev.receipt_keys, ev.eligibility_key, lambda _: True, public, lambda *_: True)


def test_baseline_hidden_held_read(tmp_path):
    controller, _, store = make(tmp_path)
    add(store, '1', target='556', action='pause')
    add(store, '2')
    with store.connection() as db:
        db.execute('INSERT INTO chat_turn_withdrawals VALUES (?,?,?,?)',
                   (scope().guild_id, scope().user_id, '10001', time.time()))
    ev = filtered_read(controller, scope(), lambda target: target != '556')
    assert len([r for r in ev.receipts if r.value['channel_id'] != '556']) == 1


def test_baseline_redacted_change(tmp_path):
    controller, _, store = make(tmp_path)
    add(store, '1', grounded_=False)
    ev = read(controller, scope())
    with store.connection() as db:
        db.execute('UPDATE gene_controls SET result=? WHERE id=?', (json.dumps({'output': 'hidden changed'}), '1'))
    recheck_recent_controls(store, ev.receipt_keys, ev.eligibility_key, lambda _: True, public, lambda *_: True)


def test_visible_content_change_stales(tmp_path):
    from fri.kernel.epochs import Stale
    controller, _, store = make(tmp_path)
    add(store, '1')
    ev = filtered_read(controller, scope(), lambda _: True)
    with store.connection() as db:
        db.execute('UPDATE gene_controls SET result=? WHERE id=?', (json.dumps({'output': 'changed'}), '1'))
    with pytest.raises(Stale):
        recheck_recent_controls(store, ev.receipt_keys, ev.eligibility_key, lambda _: True, public, lambda *_: True)
