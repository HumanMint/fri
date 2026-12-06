import asyncio
import json
import threading
import time

import pytest
from fastapi.responses import JSONResponse
from state_world import CHANNEL, CONVERSATION, FRI, GUILD, USER, make

from fri.fri_actions import Actions
from fri.gene_controls import current_music_context, grounded, just_played
from fri.kernel import epochs
from fri.kernel.audience import Audience
from fri.kernel.epochs import Stale
from fri.kernel.ids import ConversationId, UserId
from fri.state.control_api import Scope
from fri.state.controls_evidence import recheck_recent_controls
from fri.state.errors import ContextRefused
from fri.state.facade import State


@pytest.fixture(autouse=True)
def reset_epochs(monkeypatch):
    monkeypatch.setattr(epochs, '_source', epochs.MemoryEpochs())
    monkeypatch.setattr(epochs, '_thread', threading.get_ident())


def scope(conversation=CONVERSATION, **changes):
    return Scope(**({'guild_id': GUILD, 'user_id': USER, 'channel_id': CHANNEL,
                     'conversation_id': conversation} | changes))


def audience(body):
    conv = ConversationId(body.conversation_id)
    return Audience.dm(UserId(body.user_id), conv) if conv.private else public(conv.channel_id)


def public(channel):
    return Audience.channel(ConversationId('public:' + channel), everyone_can_read=True)


def add(store, identifier, *, age=1, target=CHANNEL, action='play', grounded_=True, conversation=CONVERSATION):
    payload = {'guild_id': GUILD, 'conversation_id': conversation, 'action': action, 'argument': 'song',
               'target_channel_id': target, 'grounded': grounded_, 'source': {'id': str(10000 + int(identifier))}}
    with store.connection() as db:
        db.execute('INSERT INTO gene_controls(id,user_id,created,state,payload,result) VALUES (?,?,?,?,?,?)',
                   (identifier, USER, time.time()-age, 'finished', json.dumps(payload), json.dumps({'output': 'ok'})))


def read(controller, body):
    return asyncio.run(State(controller).controls.recent_evidence(body, audience(body), public, lambda _: True))


def thaw(value):
    if hasattr(value, 'items'):
        return {k: thaw(v) for k, v in value.items()}
    if isinstance(value, tuple):
        return [thaw(v) for v in value]
    return value


def test_route_parity_and_guarded_dm(tmp_path):
    controller, client, store = make(tmp_path)
    for i in range(4):
        add(store, str(i + 1), age=10+i)
    for body in (scope(), scope('private:900')):
        ev = read(controller, body)
        response = client.post('/controls/recent', headers={'Authorization': 'Bearer ' + FRI}, json=body.model_dump())
        assert response.status_code == 200
        assert json.dumps({'receipts': [thaw(r.value) for r in ev.receipts], 'correctable': ev.correctable.value}) == json.dumps({**response.json(), 'receipts': grounded(response.json()['receipts'])})
    bad = scope(guild_id='777')
    response = client.post('/controls/recent', headers={'Authorization': 'Bearer ' + FRI}, json=bad.model_dump())
    with pytest.raises(ContextRefused) as e:
        read(controller, bad)
    assert (e.value.status, str(e.value)) == (response.status_code, response.json()['detail'])
    with pytest.raises(Stale):
        asyncio.run(State(controller).controls.recent_evidence(scope(), public(CHANNEL), lambda _: None, lambda _: True))


def test_exact_rows_permission_and_grounding(tmp_path):
    controller, _, store = make(tmp_path)
    add(store, '1', age=20, grounded_=False, target='556')
    ev = read(controller, scope())
    assert ev.receipts[0].audience == public(CHANNEL)
    receipt = grounded([thaw(ev.receipts[0].value)])[0]
    assert receipt['argument'] == '[not kept]' and receipt['result']['output'] == '[not kept]'
    def allowed(channel):
        return channel == '556'
    recheck_recent_controls(store, ev.receipt_keys, ev.eligibility_key, allowed, public, lambda *_: True)
    add(store, '2', age=5, action='pause')
    add(store, '3', age=4, action='pause')
    add(store, '4', age=3, action='pause')
    recheck_recent_controls(store, ev.receipt_keys, ev.eligibility_key, allowed, public, lambda *_: True)
    with pytest.raises(Stale):
        recheck_recent_controls(store, ev.receipt_keys, ev.eligibility_key, lambda _: False, public, lambda *_: True)
    with pytest.raises(Stale):
        recheck_recent_controls(store, ev.receipt_keys, ev.eligibility_key, allowed, public, lambda *_: True, held_messages=['10001'])
    with store.connection() as db:
        db.execute("UPDATE gene_controls SET result=? WHERE id='1'", (json.dumps({'output': 'changed'}),))
    recheck_recent_controls(store, ev.receipt_keys, ev.eligibility_key, allowed, public, lambda *_: True)


def test_correction_and_expiry_and_legacy(tmp_path, monkeypatch):
    controller, _, store = make(tmp_path)
    add(store, '1', age=1)
    ev = read(controller, scope())
    receipts = grounded([thaw(r.value) for r in ev.receipts])
    # Model the old wire value without changing the modern route or its call site.
    actions = Actions.__new__(Actions)
    actions.message = 'not the one, i meant join us for a bite'
    action = {'action': 'play', 'argument': 'join us for a bite'}
    actions.music_receipts = receipts
    for wire, expected in ((True, True), (False, False), (None, True), ({}.get('correctable'), True)):
        actions.music_correctable = wire
        assert actions.correcting(action) is expected
    actions.music_receipts = []  # The fresh allowed-channel filter omitted the target.
    actions.music_correctable = None
    assert not actions.correcting(action)
    assert current_music_context(receipts)
    from fri.state.control_store import source_key
    with store.connection() as db:
        db.execute('INSERT INTO gene_control_origins VALUES (?,?)', (source_key(GUILD, 'correction:1'), time.time()))
    with pytest.raises(Stale):
        recheck_recent_controls(store, ev.receipt_keys, ev.eligibility_key, lambda _: True, public, lambda *_: True)
    ev = read(controller, scope())
    assert ev.correctable.value is False
    with store.connection() as db:
        db.execute('DELETE FROM gene_control_origins')
    with pytest.raises(Stale):
        recheck_recent_controls(store, ev.receipt_keys, ev.eligibility_key, lambda _: True, public, lambda *_: True)
    ev = read(controller, scope())
    now = time.time()
    monkeypatch.setattr('fri.state.control_store.time.time', lambda: now + 601)
    with pytest.raises(Stale):
        recheck_recent_controls(store, ev.receipt_keys, ev.eligibility_key, lambda _: True, public, lambda *_: True)


def test_new_play_stales_negative_and_snapshot_withdrawal(tmp_path):
    controller, _, store = make(tmp_path)
    ev = read(controller, scope())
    assert ev.correctable.value is False
    add(store, '1')
    with pytest.raises(Stale):
        recheck_recent_controls(store, ev.receipt_keys, ev.eligibility_key, lambda _: True, public, lambda *_: True)
    ev = read(controller, scope())
    with store.connection() as db:
        db.execute('INSERT INTO chat_turn_withdrawals VALUES (?,?,?,?)', (GUILD, USER, '10001', time.time()))
    with pytest.raises(Stale):
        recheck_recent_controls(store, ev.receipt_keys, ev.eligibility_key, lambda _: True, public, lambda *_: True)
    refreshed = read(controller, scope())
    assert not refreshed.receipts and refreshed.correctable.value is False


def test_music_context_is_two_minutes_not_correction_window(tmp_path, monkeypatch):
    controller, _, store = make(tmp_path)
    add(store, '1', age=150)
    ev = read(controller, scope())
    receipts = grounded([thaw(r.value) for r in ev.receipts])
    assert ev.correctable.value is True and just_played(receipts)
    assert not current_music_context(receipts)


def test_private_receipt_cannot_be_relabelled(tmp_path):
    controller, _, store = make(tmp_path)
    body = scope('private:900')
    add(store, '1', conversation='private:900')
    ev = read(controller, body)
    assert ev.receipts[0].audience == audience(body)
    assert not ev.receipts[0].audience.allows(public(CHANNEL))
    with pytest.raises(Stale):
        asyncio.run(State(controller).controls.recent_evidence(body, public(CHANNEL), public, lambda _: True))


def test_twin_store_route_bytes(tmp_path, monkeypatch):
    now = time.time()
    monkeypatch.setattr('fri.state.control_store.time.time', lambda: now)
    first, second = tmp_path / 'first', tmp_path / 'second'
    first.mkdir()
    second.mkdir()
    controller, _, left = make(first)
    _, client, right = make(second)
    for store in (left, right):
        for i in range(1, 6):
            add(store, str(i), age=i, grounded_=i % 2 == 0)
    ev = read(controller, scope())
    response = client.post('/controls/recent', headers={'Authorization': 'Bearer ' + FRI}, json=scope().model_dump())
    from fri.state.control_api import read_recent_controls
    from fri.state.control_store import Controls
    assert JSONResponse(content=read_recent_controls(Controls(left), scope())).body == response.content
    actual = {'receipts': [thaw(r.value) for r in ev.receipts], 'correctable': ev.correctable.value}
    assert JSONResponse(content=actual).body == JSONResponse(content={**response.json(), 'receipts': grounded(response.json()['receipts'])}).body


def test_real_fresh_channel_filter_rechecks_target(tmp_path):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    controller, client, store = make(tmp_path)
    add(store, '1', target='556', grounded_=False, conversation='private:900')
    add(store, '2', target='557', action='pause', conversation='private:900')
    permissions = SimpleNamespace(view_channel=True, read_message_history=True)
    channel = SimpleNamespace(id=556, guild=SimpleNamespace(id=444), parent_id=None, nsfw=False,
                              permissions_for=lambda _: permissions)
    fri = SimpleNamespace(workshop_id=50, get_channel=lambda identifier: channel if identifier == 556 else None)
    agent = SimpleNamespace(fri=fri, config={'enabled': True}, state={'history_channels': [], 'channels': ['556']},
                            member=AsyncMock(return_value=object()), allowed=lambda _: True)
    actions = Actions.__new__(Actions)
    actions.agent, actions.fri = agent, fri
    actions.user, actions.guild, actions.channel, actions.public = 101, 444, 900, False
    actions.sources = set()

    async def filter_now():
        return await actions.channels(fresh=True)

    readable = asyncio.run(filter_now())
    body = scope('private:900')
    ev = asyncio.run(State(controller).controls.recent_evidence(body, audience(body), public, readable.__contains__))
    response = client.post('/controls/recent', headers={'Authorization': 'Bearer ' + FRI}, json=body.model_dump())
    filtered = grounded([r for r in response.json()['receipts'] if r['channel_id'] in readable])
    assert [thaw(r.value) for r in ev.receipts] == filtered and len(filtered) == 1
    recheck_recent_controls(store, ev.receipt_keys, ev.eligibility_key, readable.__contains__, public, lambda *_: True)
    permissions.view_channel = False
    readable = asyncio.run(filter_now())
    assert not grounded([thaw(r.value) for r in ev.receipts if r.value['channel_id'] in readable])
    with pytest.raises(Stale):
        recheck_recent_controls(store, ev.receipt_keys, ev.eligibility_key, readable.__contains__, public, lambda *_: True)
    assert agent.member.await_args.kwargs['fresh'] is True


def test_recheck_refuses_moved_origin_audience(tmp_path):
    controller, _, store = make(tmp_path)
    add(store, '1')
    ev = read(controller, scope())
    def narrowed(channel):
        return Audience.channel(ConversationId('public:' + channel), everyone_can_read=False)
    with pytest.raises(Stale):
        recheck_recent_controls(store, ev.receipt_keys, ev.eligibility_key, lambda _: True, narrowed, lambda *_: True)
    restricted = asyncio.run(State(controller).controls.recent_evidence(scope(), narrowed(CHANNEL), narrowed, lambda _: True))
    with pytest.raises(Stale):
        recheck_recent_controls(store, restricted.receipt_keys, restricted.eligibility_key, lambda _: True, public, lambda *_: True)


def test_legacy_fallback_rechecks_filtered_grounded_receipts(tmp_path, monkeypatch):
    from fri.state.controls_evidence import materialize

    controller, _, store = make(tmp_path)
    add(store, '1', age=590, target='556')
    ev = read(controller, scope())
    allowed = {'556'}
    selected = tuple(key for key in ev.receipt_keys if key.target in allowed)

    def fallback(keys):
        rows = [materialize(store, key, allowed.__contains__) for key in keys]
        if any(row is None for row in rows):
            raise Stale(frozenset())
        return just_played(grounded(rows))

    expected = fallback(selected)
    assert expected is True
    now = time.time()
    monkeypatch.setattr('fri.state.control_store.time.time', lambda: now + 20)
    assert fallback(selected) is False  # The 10-minute fallback expired without a row mutation.
    allowed.clear()
    with pytest.raises(Stale):
        fallback(selected)


def test_counter_retries_a_worker_overtaken_by_withdrawal(tmp_path, monkeypatch):
    from fri.kernel.evidence import SourceRef
    from fri.state import facade

    controller, _, store = make(tmp_path)
    add(store, '1')
    started, release, calls = threading.Event(), threading.Event(), []
    select = facade.selection

    def blocked(*args):
        calls.append(1)
        result = select(*args)
        if len(calls) == 1:
            started.set()
            assert release.wait(10)
        return result

    monkeypatch.setattr(facade, 'selection', blocked)

    async def run():
        task = asyncio.create_task(State(controller).controls.recent_evidence(scope(), audience(scope()), public, lambda _: True))
        assert await asyncio.to_thread(started.wait, 10)
        with pytest.raises(NotImplementedError):
            await epochs.withdraw_message('10001')
        epochs._source.bump([SourceRef('message', '10001')])
        release.set()
        return await task

    ev = asyncio.run(run())
    assert len(calls) == 2
    assert (SourceRef('message', '10001'), 1) in ev.receipts[0].read_set.pairs


def test_scan_limit_precedes_scope_filter_and_output_truncation(tmp_path):
    controller, client, store = make(tmp_path)
    add(store, '1', age=100)
    for i in range(2, 32):
        add(store, str(i), age=50-i, conversation='public:556', action='pause')
    ev = read(controller, scope())
    assert not ev.receipts and ev.correctable.value is True
    with store.connection() as db:
        db.execute('DELETE FROM gene_controls WHERE id=?', ('2',))
        db.execute('UPDATE gene_controls SET result=? WHERE id=?', (json.dumps({'output': 'x' * 1200}), '1'))
    ev = read(controller, scope())
    route = client.post('/controls/recent', headers={'Authorization': 'Bearer ' + FRI}, json=scope().model_dump())
    assert len(ev.receipts) == 1 and len(ev.receipts[0].value['result']['output']) == 1000
    assert thaw(ev.receipts[0].value) == route.json()['receipts'][0]


def test_selected_row_disappearance_and_source_replacement(tmp_path):
    controller, _, store = make(tmp_path)
    add(store, '1')
    ev = read(controller, scope())
    with store.connection() as db:
        row = db.execute('SELECT payload FROM gene_controls WHERE id=?', ('1',)).fetchone()
        payload = json.loads(row['payload'])
        payload['source']['id'] = '20001'
        db.execute('UPDATE gene_controls SET payload=? WHERE id=?', (json.dumps(payload), '1'))
    with pytest.raises(Stale):
        recheck_recent_controls(store, ev.receipt_keys, ev.eligibility_key, lambda _: True, public, lambda *_: True)
    with store.connection() as db:
        db.execute('DELETE FROM gene_controls WHERE id=?', ('1',))
    with pytest.raises(Stale):
        recheck_recent_controls(store, ev.receipt_keys, ev.eligibility_key, lambda _: True, public, lambda *_: True)


def test_recheck_refuses_narrowed_controller_scope(tmp_path):
    from dataclasses import replace

    from fastapi import HTTPException

    from fri.state.control_api import check_controls_scope

    controller, _, store = make(tmp_path)
    add(store, '1')
    ev = read(controller, scope())
    settings = replace(controller.settings, agent_channels='556')

    def allowed_scope(guild, channel):
        try:
            check_controls_scope(settings, scope(guild_id=guild, channel_id=channel))
        except HTTPException:
            return False
        return True

    with pytest.raises(Stale):
        recheck_recent_controls(store, ev.receipt_keys, ev.eligibility_key, lambda _: True, public, allowed_scope)
