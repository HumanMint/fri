import asyncio
import threading
import time

import pytest
from state_world import CHANNEL, FRI, GUILD, USER, make

from fri.fri_channel_withdrawal import ChannelWithdrawals
from fri.fri_turn_withdrawal import SavedTurns
from fri.kernel import epochs
from fri.kernel.audience import Audience
from fri.kernel.epochs import Stale
from fri.kernel.ids import ConversationId
from fri.state import facade
from fri.state.facade import State
from fri.state.fri_agent_api import Context


@pytest.fixture(autouse=True)
def reset_epochs(monkeypatch):
    monkeypatch.setattr(epochs, '_source', epochs.MemoryEpochs())
    monkeypatch.setattr(epochs, '_thread', threading.get_ident())


def public(channel, everyone=True):
    return Audience.channel(ConversationId('public:' + channel), everyone_can_read=everyone)


def seed(store):
    now = time.time()
    with store.connection() as db:
        for n in range(11):
            db.execute('INSERT INTO fri_explore_notes VALUES (?,?,?,?,?,?,?,?)',
                       (CHANNEL, USER, str(1000+n//2), 'music' if n % 2 else 'games',
                        f'topic {n}', f'evidence {n}', now-n*86400, now-(n//2)))


class Scope:
    def __init__(self):
        self.channels = {CHANNEL: (GUILD, public(CHANNEL), None), '558': (GUILD, public('558'), CHANNEL)}
        self.allowed = True
        self.messages = set()
        self.channels_held = False

    def resolve(self, channel):
        return self.channels.get(channel)

    def admitted(self, guild, channel, user):
        return self.allowed

    def withheld(self, ids):
        return self.messages.intersection(ids)

    def holding(self):
        return self.channels_held

    def args(self):
        return self.resolve, self.admitted, self.withheld, self.holding


def run_read(controller, scope, destination=CHANNEL, body=None):
    body = body or Context(guild_id=GUILD, user_id=USER, channel_id=CHANNEL)
    return asyncio.run(State(controller).agent.history_evidence(body, destination, *scope.args()))


def check(controller, evidence, scope):
    return asyncio.run(State(controller).agent.recheck_history(evidence, *scope.args()))


def rows(evidence):
    return [dict(r.value) for r in evidence.topics]


def test_projection_and_admitted_child(tmp_path):
    controller, client, store = make(tmp_path)
    seed(store)
    scope = Scope()
    evidence = run_read(controller, scope, '558')
    response = client.post('/agent/context', headers={'Authorization': 'Bearer '+FRI},
                           json={'guild_id': GUILD, 'user_id': USER, 'channel_id': CHANNEL})
    assert response.status_code == 200
    assert rows(evidence) == response.json()['historical_topics']
    with store.connection() as db:
        legacy = db.execute('SELECT user_id,source_id,category,topic,evidence,source_at FROM fri_explore_notes '
                            'WHERE channel_id=? AND user_id=? ORDER BY learned_at DESC LIMIT ?',
                            (CHANNEL, USER, 8)).fetchall()
    assert [{k: row[k] for k in row if k != 'source_date'} for row in rows(evidence)] == [dict(row) for row in legacy]
    assert len(evidence.keys) == 8
    assert list(rows(evidence)[0]) == ['user_id', 'source_id', 'category', 'topic', 'evidence', 'source_at', 'source_date']
    check(controller, evidence, scope)
    scope.channels[CHANNEL] = (GUILD, public(CHANNEL, False), None)
    with pytest.raises(Stale):
        run_read(controller, scope, '558')


@pytest.mark.parametrize('mutation', ['change', 'replace', 'expire', 'delete', 'revision', 'source', 'permission', 'origin', 'destination', 'message_hold', 'channel_hold'])
def test_exact_recheck(tmp_path, mutation):
    controller, _, store = make(tmp_path)
    seed(store)
    scope = Scope()
    evidence = run_read(controller, scope, '558')
    key = evidence.keys[0]
    with store.connection() as db:
        params = (key.channel, key.user, key.source, key.category)
        where = ' WHERE channel_id=? AND user_id=? AND source_id=? AND category=?'
        if mutation == 'change':
            db.execute('UPDATE fri_explore_notes SET topic="changed"'+where, params)
        elif mutation == 'replace':
            db.execute('UPDATE fri_explore_notes SET learned_at=learned_at+1'+where, params)
        elif mutation == 'expire':
            db.execute('UPDATE fri_explore_notes SET learned_at=0'+where, params)
        elif mutation == 'delete':
            db.execute('DELETE FROM fri_explore_notes'+where, params)
        elif mutation == 'revision':
            db.execute('INSERT INTO chat_revisions(user_id,revision) VALUES (?,1)', (USER,))
        elif mutation == 'source':
            db.execute('INSERT INTO chat_turn_withdrawals VALUES (?,?,?,?)', (GUILD, USER, key.source, time.time()))
    if mutation == 'permission':
        scope.allowed = False
    elif mutation == 'origin':
        scope.channels[CHANNEL] = ('777', public(CHANNEL), None)
    elif mutation == 'destination':
        scope.channels['558'] = (GUILD, public('558'), '999')
    elif mutation == 'message_hold':
        scope.messages.add(key.source)
    elif mutation == 'channel_hold':
        scope.channels_held = True
    with pytest.raises(Stale):
        check(controller, evidence, scope)


def test_real_queue_views(tmp_path):
    controller, _, store = make(tmp_path)
    seed(store)
    scope = Scope()
    agent = type('Agent', (), {'fri': type('Fri', (), {'data': None, 'guild_id': int(GUILD), 'capabilities': ()})()})()
    turns, channels = SavedTurns(agent), ChannelWithdrawals(agent)
    scope.withheld = turns.withheld
    scope.holding = channels.holding
    evidence = run_read(controller, scope)
    turns.pending[evidence.keys[0].source] = {'queued_at': time.time()}
    with pytest.raises(Stale):
        check(controller, evidence, scope)
    with pytest.raises(Stale):
        run_read(controller, scope)
    turns.pending.clear()
    channels.withdraw(GUILD, CHANNEL, send=False)
    with pytest.raises(Stale):
        check(controller, evidence, scope)


def test_no_fallback_and_fresh_selection(tmp_path):
    controller, _, store = make(tmp_path)
    seed(store)
    scope = Scope()
    evidence = run_read(controller, scope)
    key = evidence.keys[0]
    with store.connection() as db:
        db.execute('DELETE FROM fri_explore_notes WHERE channel_id=? AND user_id=? AND source_id=? AND category=?',
                   (key.channel, key.user, key.source, key.category))
    with pytest.raises(Stale):
        check(controller, evidence, scope)
    assert len(run_read(controller, scope).keys) == 8


def test_unknown_hold_and_access_fail_closed(tmp_path):
    controller, _, store = make(tmp_path)
    seed(store)
    scope = Scope()
    scope.withheld = lambda _: None
    with pytest.raises(Stale):
        run_read(controller, scope)
    scope.withheld = lambda _: set()
    scope.holding = lambda: None
    with pytest.raises(Stale):
        run_read(controller, scope)
    scope.holding = lambda: False
    scope.channels['558'] = (GUILD, public('558'), '999')
    with pytest.raises(Stale):
        run_read(controller, scope, '558')


def test_selection_scope_change_and_cancellation(tmp_path, monkeypatch):
    controller, _, store = make(tmp_path)
    seed(store)
    scope = Scope()
    entered, release = threading.Event(), threading.Event()
    original = facade.select_topics
    def paused(*args, **kwargs):
        value = original(*args, **kwargs)
        entered.set()
        assert release.wait(5)
        return value
    monkeypatch.setattr(facade, 'select_topics', paused)
    async def exercise(cancel=False):
        task = asyncio.create_task(State(controller).agent.history_evidence(
            Context(guild_id=GUILD, user_id=USER, channel_id=CHANNEL), '558', *scope.args()))
        assert await asyncio.to_thread(entered.wait, 5)
        if cancel:
            task.cancel()
            release.set()
            with pytest.raises(asyncio.CancelledError):
                await task
        else:
            scope.channels[CHANNEL] = (GUILD, public(CHANNEL, False), None)
            release.set()
            with pytest.raises(Stale):
                await task
    asyncio.run(exercise())
    scope.channels[CHANNEL] = (GUILD, public(CHANNEL), None)
    entered.clear()
    release.clear()
    asyncio.run(exercise(cancel=True))


def test_marked_and_closed_queue(tmp_path):
    controller, _, store = make(tmp_path)
    seed(store)
    scope = Scope()
    agent = type('Agent', (), {'fri': type('Fri', (), {'data': None, 'guild_id': int(GUILD), 'capabilities': ()})()})()
    turns = SavedTurns(agent)
    scope.withheld = turns.withheld
    evidence = run_read(controller, scope)
    turns.marked[evidence.keys[0].source] = time.time()
    with pytest.raises(Stale):
        check(controller, evidence, scope)
    turns.marked.clear()
    turns.closed_until = time.time() + 60
    with pytest.raises(Stale):
        run_read(controller, scope)


def test_withdrawal_queued_while_selection_waits(tmp_path, monkeypatch):
    controller, _, store = make(tmp_path)
    seed(store)
    scope = Scope()
    agent = type('Agent', (), {'fri': type('Fri', (), {
        'data': None, 'guild_id': int(GUILD), 'capabilities': ('turn-withdrawal', 'saved-turn-withdrawal')})()})()
    turns = SavedTurns(agent)
    monkeypatch.setattr(turns, 'kick', lambda: None)
    scope.withheld = turns.withheld
    before = run_read(controller, scope)
    entered, release = threading.Event(), threading.Event()
    original = facade.select_topics
    def paused(*args, **kwargs):
        value = original(*args, **kwargs)
        entered.set()
        assert release.wait(5)
        return value
    monkeypatch.setattr(facade, 'select_topics', paused)
    async def exercise():
        task = asyncio.create_task(State(controller).agent.history_evidence(
            Context(guild_id=GUILD, user_id=USER, channel_id=CHANNEL), CHANNEL, *scope.args()))
        assert await asyncio.to_thread(entered.wait, 5)
        turns.withdraw([before.keys[0].source], server=GUILD, deleted=True)
        assert before.keys[0].source in turns.pending
        with pytest.raises(Stale):
            await State(controller).agent.recheck_history(before, *scope.args())
        release.set()
        with pytest.raises(Stale):
            await task
    asyncio.run(exercise())


def test_reduced_and_alternate_guild_shapes(tmp_path):
    from dataclasses import replace
    from types import SimpleNamespace

    from fastapi.testclient import TestClient

    from fri.state.api import create_app

    original, _, _ = make(tmp_path)
    settings = replace(original.settings, agent_history_channels='559', meme_channel_ids='560')
    app = create_app(settings)
    controller, client = SimpleNamespace(app=app, settings=settings), TestClient(app)
    scope = Scope()
    for channel in ('559', '560'):
        scope.channels[channel] = (GUILD, public(channel), None)
        for cutoffs in (False, True):
            body = Context(guild_id=GUILD, user_id=USER, channel_id=channel, discord_cutoffs=cutoffs)
            response = client.post('/agent/context', headers={'Authorization': 'Bearer '+FRI}, json=body.model_dump())
            assert list(response.json()) == ['enabled', 'revision', 'removed_at'] + (['removed_at_discord'] if cutoffs else [])
            assert rows(run_read(controller, scope, channel, body)) == []
    scope.channels['78'] = ('777', public('78'), None)
    body = Context(guild_id='777', user_id=USER, channel_id='78')
    response = client.post('/agent/context', headers={'Authorization': 'Bearer '+FRI}, json=body.model_dump())
    assert response.status_code == 200 and response.json()['historical_topics'] == [] and 'summary' in response.json()
    assert rows(run_read(controller, scope, '78', body)) == []


def test_bad_body_and_scope_refusal(tmp_path):
    from fri.state.errors import ContextRefused
    controller, _, _ = make(tmp_path)
    scope = Scope()
    for body, status in ((Context(guild_id=GUILD, user_id=USER, channel_id='999'), 403),
                         (Context(guild_id=GUILD, user_id=USER, channel_id=CHANNEL).model_copy(update={'guild_id': None}), 422)):
        with pytest.raises(ContextRefused) as error:
            run_read(controller, scope, body=body)
        assert error.value.status == status
    with pytest.raises(Stale):
        run_read(controller, scope, 'private:900')


def test_clear_chats_stales_old_but_fresh_keeps_topics(tmp_path):
    controller, _, store = make(tmp_path)
    seed(store)
    scope = Scope()
    evidence = run_read(controller, scope)
    store.clear_chats(USER)
    with pytest.raises(Stale):
        check(controller, evidence, scope)
    fresh = run_read(controller, scope)
    assert fresh.revision == evidence.revision + 1
    assert rows(fresh) == rows(evidence)


def test_memory_off_erases_topics(tmp_path):
    controller, _, store = make(tmp_path)
    seed(store)
    scope = Scope()
    evidence = run_read(controller, scope)
    store.personal_control(USER, 'disable')
    with pytest.raises(Stale):
        check(controller, evidence, scope)
    disabled = run_read(controller, scope)
    assert not disabled.enabled and not disabled.topics
    store.personal_control(USER, 'enable')
    assert not run_read(controller, scope).topics


def test_store_failure_is_unavailable(tmp_path, monkeypatch):
    from fri.state.errors import ContextUnavailable
    controller, _, store = make(tmp_path)
    seed(store)
    def broken(*args, **kwargs):
        raise OSError('synthetic failure')
    monkeypatch.setattr(facade, 'select_topics', broken)
    with pytest.raises(ContextUnavailable):
        run_read(controller, Scope())


def test_retention_boundary_without_substitution(tmp_path, monkeypatch):
    controller, _, store = make(tmp_path)
    scope = Scope()
    now = time.time()
    monkeypatch.setattr('fri.state.fri_explore_store.time.time', lambda: now)
    with store.connection() as db:
        db.execute('INSERT INTO fri_explore_notes VALUES (?,?,?,?,?,?,?,?)',
                   (CHANNEL, USER, '1001', 'music', 'boundary', 'words', now, now-90*86400))
        db.execute('INSERT INTO fri_explore_notes VALUES (?,?,?,?,?,?,?,?)',
                   (CHANNEL, USER, '1002', 'games', 'expired', 'words', now, now-90*86400-1))
    evidence = run_read(controller, scope)
    assert [r['topic'] for r in rows(evidence)] == ['boundary']
    monkeypatch.setattr('fri.state.fri_explore_store.time.time', lambda: now+0.01)
    with pytest.raises(Stale):
        check(controller, evidence, scope)


@pytest.mark.parametrize('deleted', [False, True])
def test_persisted_source_withdrawal(tmp_path, deleted):
    controller, _, store = make(tmp_path)
    seed(store)
    scope = Scope()
    evidence = run_read(controller, scope)
    store.withdraw_turn(GUILD, 'public:'+CHANNEL, USER, evidence.keys[0].source, deleted=deleted)
    with pytest.raises(Stale):
        check(controller, evidence, scope)


def test_durable_destination_withdrawal(tmp_path):
    controller, _, store = make(tmp_path)
    seed(store)
    scope = Scope()
    evidence = run_read(controller, scope, '558')
    with store.connection() as db:
        db.execute('INSERT INTO chat_channel_withdrawals VALUES (?,?,?)', (GUILD, '558', time.time()))
    with pytest.raises(Stale):
        check(controller, evidence, scope)
    with pytest.raises(Stale):
        run_read(controller, scope, '558')


@pytest.mark.parametrize('binding', ['different_origin', 'different_destination', 'server_origin'])
def test_audience_must_name_actual_channels(tmp_path, binding):
    controller, _, store = make(tmp_path)
    seed(store)
    scope = Scope()
    if binding == 'different_origin':
        scope.channels[CHANNEL] = (GUILD, public('559'), None)
    elif binding == 'different_destination':
        scope.channels['558'] = (GUILD, public('559'), CHANNEL)
    else:
        scope.channels[CHANNEL] = (GUILD, Audience.server(), None)
    with pytest.raises(Stale):
        run_read(controller, scope, '558')


def test_child_profile_cannot_override_actual_parent_selector(tmp_path):
    from dataclasses import replace
    from types import SimpleNamespace

    from fri.state.api import create_app

    original, _, _ = make(tmp_path)
    settings = replace(original.settings, agent_channels=original.settings.agent_channels + ',558')
    app = create_app(settings)
    controller = SimpleNamespace(app=app, settings=settings)
    store = app.state.store
    seed(store)
    with store.connection() as db:
        db.execute('UPDATE fri_explore_notes SET channel_id=? WHERE channel_id=?', ('558', CHANNEL))
    scope = Scope()
    body = Context(guild_id=GUILD, user_id=USER, channel_id='558')
    with pytest.raises(Stale):
        run_read(controller, scope, '558', body)


def test_offline_leaves_legacy_cleanup_to_the_http_read(tmp_path):
    controller, client, store = make(tmp_path)
    seed(store)
    now = time.time()
    with store.connection() as db:
        db.execute('INSERT INTO agent_summaries(channel_id,body,authors,at,revisions) VALUES (?,?,?,?,?)',
                   (CHANNEL, 'stale summary', '["99"]', now, '{"99":100}'))
        db.executemany('INSERT INTO fri_explore_notes VALUES (?,?,?,?,?,?,?,?)', [
            ('559', '99', '999', 'music', 'expired elsewhere', 'synthetic', now, now - 91 * 86400),
            (CHANNEL, USER, '998', 'music', 'expired here', 'synthetic', now, now - 91 * 86400),
        ])

    def stored_counts():
        with store.connection() as db:
            summaries = db.execute('SELECT count(*) FROM agent_summaries WHERE channel_id=?', (CHANNEL,)).fetchone()[0]
            expired = db.execute("SELECT count(*) FROM fri_explore_notes WHERE source_id IN ('998','999')").fetchone()[0]
            return summaries, expired

    first = run_read(controller, Scope())
    assert stored_counts() == (1, 2)
    body = {'guild_id': GUILD, 'user_id': USER, 'channel_id': CHANNEL}
    headers = {'Authorization': 'Bearer '+FRI}
    response = client.post('/agent/context', headers=headers, json=body)
    assert response.status_code == 200
    assert response.json()['summary'] == ''
    assert response.json()['historical_topics'] == rows(first)
    assert stored_counts() == (0, 0)
    assert client.post('/agent/context', headers=headers, json=body).content == response.content
