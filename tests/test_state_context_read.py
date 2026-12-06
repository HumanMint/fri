"""`/chat/context` as a pure read (A-3b PR 1, D-024, D-028): the same bytes the route answered before its body moved out
(tests/golden/state_context.json, recorded on the old handler), read with no write, and the passes that took over the
writes never change what it returns. Synthetic stores (tests/state_context_cases.py), built at a frozen clock."""

import asyncio
import hashlib
import json
import logging
import shutil
import sqlite3
import threading
from pathlib import Path

import pytest
import state_context_cases as cases
from state_context_cases import ALL, DM, GOLDEN, T0, flag_key
from state_world import CONVERSATION, GUILD, USER, body, make, raw, seed

from fri.kernel import epochs
from fri.kernel.audience import Audience
from fri.kernel.ids import ConversationId, UserId
from fri.state import context_read, read_passes
from fri.state.api import chat_context
from fri.state.embed import Controller
from fri.state.errors import ContextRefused, ContextUnavailable
from fri.state.facade import State

GOLDENS = json.loads(GOLDEN.read_text())
BY_FLAGS = {flag_key(f): f for f in cases.FLAGS}
CASES = cases.cases()
KEYS = [(name, key) for name, rows in GOLDENS.items() for key in rows if name in CASES]
MENTIONS = [name for name in GOLDENS if name.startswith('mention')]


@pytest.fixture(scope='module', autouse=True)
def frozen():
    with cases.Frozen():
        yield


@pytest.fixture(autouse=True)
def loop_epochs(monkeypatch):
    source = epochs.MemoryEpochs()
    monkeypatch.setattr(epochs, '_source', source)
    monkeypatch.setattr(epochs, '_thread', threading.get_ident())
    return source


@pytest.fixture(scope='module')
def root(tmp_path_factory):
    return tmp_path_factory.mktemp('read')


@pytest.fixture(scope='module')
def worlds(root):
    made = {}

    def world(name):
        if name not in made:
            if name in MENTIONS:
                factory = cases.mention_case if name == 'mention' else cases.expired_mention
                folder, controller, client, store, request = factory(root)
                made[name] = (folder, controller, client, store, request)
            else:
                builder, conversation, _ = CASES[name]
                made[name] = (*cases.build(root, name, builder, conversation, None), None)
        return made[name]
    return world


def digest(store):
    return hashlib.sha256(Path(store.path).read_bytes()).hexdigest()


# --- the goldens ----------------------------------------------------------------------------------------------------

@pytest.mark.parametrize('name,key', KEYS, ids=lambda v: str(v))
def test_the_route_answers_the_goldens_byte_for_byte_and_writes_nothing(worlds, name, key):
    _, _, client, store, _ = worlds(name)
    before = digest(store)
    answer = cases.route(client, **cases.scope(CASES[name][1], **BY_FLAGS[key]))
    assert answer == GOLDENS[name][key]
    assert digest(store) == before  # the old handler changed the file on a read that had something to prune


@pytest.mark.parametrize('name', MENTIONS)
def test_the_mention_branch_answers_its_golden_and_writes_nothing(worlds, name):
    _, _, client, store, scope = worlds(name)
    before = digest(store)
    assert cases.route(client, **scope) == GOLDENS[name]['----']
    assert digest(store) == before


def rebuilt(ev):
    from test_state_context_evidence import rebuild
    return rebuild(ev)


@pytest.mark.parametrize('name,key', [k for k in KEYS if k[1] in ('----', 'pssd')], ids=lambda v: str(v))
def test_the_facade_rebuilds_the_goldens(worlds, name, key):
    _, controller, _, _, _ = worlds(name)
    conversation = CASES[name][1]
    audience = Audience.dm(UserId(USER), ConversationId(conversation)) if conversation == DM else Audience.channel(
        ConversationId(conversation), everyone_can_read=True)
    ev = asyncio.run(State(controller).chat.context_evidence(
        body(conversation_id=conversation, **BY_FLAGS[key]), audience,
        lambda channel: Audience.channel(ConversationId(f'public:{channel}'), everyone_can_read=True)))
    assert cases.ANSWER_KEY.sub('turn:KEY', json.dumps(rebuilt(ev))) == json.dumps(json.loads(GOLDENS[name][key]['text']))


# --- no write ------------------------------------------------------------------------------------------------------

def test_the_reader_cannot_write(worlds):
    store = worlds('public')[3]
    with store.connection(read=True) as db:
        for statement in ('DELETE FROM chat_turns', "INSERT INTO audit(at,actor,action,target,detail) VALUES (1,'a','b','c','d')",
                          "UPDATE chat_turns SET reply=''"):
            with pytest.raises(sqlite3.OperationalError, match='readonly'):
                db.execute(statement)


@pytest.mark.parametrize('name', sorted(CASES) + ['mention'])
def test_no_statement_but_a_select_runs_on_the_read_path(worlds, name, monkeypatch):
    store = worlds(name)[3]
    statements = []
    real = sqlite3.connect

    def spy(*args, **kwargs):
        db = real(*args, **kwargs)
        db.set_trace_callback(statements.append)
        return db

    monkeypatch.setattr(sqlite3, 'connect', spy)
    from state_world import body as make_body
    flags = BY_FLAGS['pssd'] if name not in MENTIONS else {}
    req = (make_body(conversation_id=CASES[name][1], **flags) if name not in MENTIONS
           else make_body(**worlds(name)[4]))
    context_read.read_context(store, req)
    verbs = {s.split(None, 1)[0].upper() for s in statements if s.strip()}
    assert statements and verbs <= {'SELECT', 'PRAGMA', 'BEGIN', 'COMMIT', 'WITH'}, verbs  # COMMIT ends the read transaction
    assert not any(s.upper().startswith('BEGIN IMMEDIATE') for s in statements)
    assert not any('BEGIN IMMEDIATE' in s.upper() or 'DELETE' in s.split('--')[0].upper().split() for s in statements)


# --- the passes -----------------------------------------------------------------------------------------------------

def copy_of(world, root):
    folder = Path(world[0])
    target = Path(root) / (folder.name + '-copy')
    target.mkdir(exist_ok=True)
    shutil.copy(folder / 'ctx.sqlite3', target / 'ctx.sqlite3')
    return cases.open_copy(target / 'ctx.sqlite3')


@pytest.mark.parametrize('name', sorted(CASES))
def test_running_the_passes_never_changes_what_the_read_returns(worlds, root, name):
    _, controller, _, _, _ = worlds(name)
    _, _, store = copy_of(worlds(name), root)
    conversation = CASES[name][1]
    sets = [BY_FLAGS['pssd'], BY_FLAGS['----']]
    before = [context_read.read_context(store, body(conversation_id=conversation, **flags)) for flags in sets]
    read_passes.run_passes(store)
    after = [context_read.read_context(store, body(conversation_id=conversation, **flags)) for flags in sets]
    assert [r.response for r in after] == [r.response for r in before]
    assert [r.used for r in after] == [r.used for r in before]
    read_passes.run_passes(store)  # idempotent
    assert [context_read.read_context(store, body(conversation_id=conversation, **flags)).response
            for flags in sets] == [r.response for r in before]


def test_the_passes_do_what_the_read_used_to(worlds, root):
    """The state the old read left behind, by the passes alone: what had expired or lapsed is gone from the tables."""
    from fri.state.fri_member_summary import TTL
    world = worlds('summary_lapsed')
    _, _, store = copy_of(world, root)
    count = lambda db, sql: db.execute(sql).fetchone()[0]  # noqa: E731
    with store.connection() as db:
        assert count(db, 'SELECT count(*) FROM fri_member_summaries') == 2
        assert count(db, "SELECT count(*) FROM chat_turns WHERE reply LIKE 'Earlier answer drawing%'") == 0
    read_passes.run_passes(store)
    with store.connection() as db:
        assert count(db, 'SELECT count(*) FROM fri_member_summaries') == 0
        assert count(db, "SELECT count(*) FROM chat_turns WHERE reply LIKE 'Earlier answer drawing%'") == 3
        assert count(db, 'SELECT generation FROM fri_member_summary_generations WHERE user_id=' + repr(USER)) == 1
    assert TTL == 30 * 86400
    _, _, store = copy_of(worlds('turn_boundary'), root)
    with store.connection() as db:
        assert count(db, 'SELECT count(*) FROM chat_turns WHERE at<%r' % (T0 - 7 * 86400)) == 1
    read_passes.run_passes(store)
    with store.connection() as db:
        assert count(db, 'SELECT count(*) FROM chat_turns WHERE at<%r' % (T0 - 7 * 86400)) == 0
    _, _, store = copy_of(worlds('friend_moved'), root)
    read_passes.run_passes(store)
    with store.connection() as db:  # the two exchanges that drew on the friend's words, and the note
        assert count(db, "SELECT count(*) FROM chat_turns WHERE input='what did sam mean'") == 0
        assert count(db, "SELECT count(*) FROM personal_notes WHERE evidence='i love chess'") == 0
    _, _, store = copy_of(worlds('reminders'), root)
    read_passes.run_passes(store)
    with store.connection() as db:
        assert count(db, "SELECT count(*) FROM fri_reminders WHERE id='r-expired'") == 0
        assert db.execute("SELECT state FROM fri_reminders WHERE id='r-pending-old'").fetchone()[0] == 'expired'
        assert db.execute("SELECT state FROM fri_reminders WHERE id='r-claimed-gone'").fetchone()[0] == 'failed'
        assert db.execute("SELECT state FROM fri_reminders WHERE id='r-sending-gone'").fetchone()[0] == 'uncertain'


def test_a_pending_question_past_its_ttl_goes_in_the_pass(worlds, root):
    _, _, store = copy_of(worlds('pending_expired'), root)
    read_passes.run_passes(store)
    with store.connection() as db:
        assert db.execute('SELECT count(*) FROM chat_pending').fetchone()[0] == 0


def test_a_moved_provenance_gives_its_slot_to_the_next_standing_exchange(root):
    """The one place the filter differs from the old handler's first read: that cut at six and then deleted the exchange whose
    provenance had moved, coming back one short, and the next read took six again. This is the next read, every time."""
    cases.reset_ids()
    controller, client, store = make(Path(root) / 'backfill')
    seed(store, client)
    with store.connection() as db:
        db.execute("INSERT INTO chat_turns(guild_id,channel_id,user_id,input,reply,model,effort,at,source,response_kind,burst,"
                   "provenance,attributed,audience) SELECT guild_id,channel_id,user_id,'an older one',reply,model,effort,at,"
                   "source,response_kind,burst,'[]',attributed,audience FROM chat_turns WHERE input='i love chess'")
        db.execute("UPDATE chat_turns SET id=-1 WHERE input='an older one'")
        db.execute('INSERT INTO chat_revisions VALUES (?,1)', (cases.FRIEND,))
    inputs = lambda: [t['input'] for t in context_read.read_context(store, body(**ALL)).response['turns']]  # noqa: E731
    first = inputs()
    assert first[0] == 'an older one' and len(first) == 5  # six slots; sam and the castling question are out
    read_passes.run_passes(store)
    assert inputs() == first


# --- row ids -------------------------------------------------------------------------------------------------------

def test_the_ids_name_exactly_the_rows_whose_data_is_in_the_bytes(worlds):
    store = worlds('workspace')[3]
    result = context_read.read_context(store, body(**ALL))
    response, used = result.response, result.used
    with store.connection() as db:
        def column(sql, ids, name):
            return [r[0] for r in db.execute(f'SELECT {name} FROM {sql} WHERE id IN ({",".join("?" * len(ids))}) ORDER BY id', ids)]
        assert column('chat_turns', used['turns'], 'input') == [t['input'] for t in response['turns']]
        assert [t for t in used['turns']] == sorted(used['turns'])
        assert column('memories', used['facts'], 'body') == response['facts']
        assert len(used['web_research']) == len(response['web_research'])
        assert column('jobs', used['requests'], 'kind') == [r['kind'] for r in response['requests']]
        notes = [n for scope in used['notes'].values() for n in scope]
        assert sorted(column('personal_notes', notes, 'evidence')) == sorted(n['evidence'] for n in response['personal_memory']['notes'])
        assert column('fri_work', used['loops']['saved_work'], 'title') != []
    assert used['pending'] == (GUILD, CONVERSATION, USER, used['pending'][3]) and used['pending'][3]
    assert used['member_summary'][:2] == (GUILD, USER) and response['member_summary']['generation'] == used['member_summary'][3]
    assert used['revision'] == (USER,)
    assert 'elsewhere' in used and len(used['elsewhere']) == len(response['elsewhere'])
    assert set(used) == {'notes', 'member_summary', 'revision', 'turns', 'pending', 'facts', 'elsewhere', 'requests', 'loops',
                         'web_research'}


def test_the_ids_of_a_dm_name_its_reminders(worlds):
    store = worlds('reminders')[3]
    result = context_read.read_context(store, body(conversation_id=DM, **ALL))
    with store.connection() as db:
        ids = result.used['loops']['reminders']
        bodies = [db.execute('SELECT body FROM fri_reminders WHERE id=?', (id,)).fetchone()[0] for id in ids]
    assert bodies == [r['text'] for r in result.response['loops']['reminders']]


def test_a_mention_read_names_its_grant(worlds):
    result = context_read.read_context(worlds('mention')[3], body(**worlds('mention')[4]))
    assert set(result.used) == {'grant', 'revision', 'web_research'} and len(result.used['grant']) == 64


# --- the route and the facade refuse the same requests -------------------------------------------------------------------

REFUSED = [
    ('a scope the controller doesn\'t serve', dict(channel_id='1')),
    ('another server', dict(guild_id='9999')),
    ('a mention grant in another server', dict(guild_id='9999', mention_grant='a' * 64)),
    ('an unknown mention grant', dict(mention_grant='a' * 64)),
]


@pytest.mark.parametrize('label,change', REFUSED, ids=[r[0] for r in REFUSED])
def test_the_route_and_the_facade_refuse_the_same_requests_the_same_way(worlds, label, change):
    _, controller, client, _, _ = worlds('public')
    change = dict(change)
    if 'mention_grant' in change:
        from state_context_cases import src
        change['source'] = src(5)
    answer = raw(client, **change)
    assert answer.status_code in (403, 409)
    with pytest.raises(ContextRefused) as caught:
        asyncio.run(State(controller).chat.context_evidence(
            body(**change), Audience.server(), lambda channel: None))
    assert (caught.value.status, str(caught.value)) == (answer.status_code, answer.json()['detail'])


def test_chat_context_is_the_one_function_both_call(worlds):
    _, controller, client, store, _ = worlds('public')
    read = chat_context(controller.settings, store, body(**ALL))
    assert json.dumps(read.response) == json.dumps(raw(client, **ALL).json()) and read.used['turns']


def test_a_fault_in_the_read_is_unavailable_and_logged_by_its_kind(worlds, monkeypatch, caplog):
    controller = worlds('public')[1]

    def broken(*a, **k):
        raise sqlite3.OperationalError('database is locked: a secret detail')

    monkeypatch.setattr('fri.state.facade.chat_context', broken)
    with caplog.at_level(logging.WARNING), pytest.raises(ContextUnavailable):
        asyncio.run(State(controller).chat.context_evidence(body(), Audience.server(), lambda channel: None))
    assert any('OperationalError' in r.getMessage() for r in caplog.records)
    assert not any('secret detail' in r.getMessage() for r in caplog.records)


def test_the_facade_no_longer_routes_through_http():
    import fri.state.facade as facade
    assert 'httpx' not in Path(facade.__file__).read_text()


# --- the spend guard's audit row --------------------------------------------------------------------------------------

def test_the_audit_row_is_written_where_the_cost_is_recorded_and_by_the_pass(root):
    from fri.state.store import CLAUDE_SOFT_LIMIT
    controller, client, store = make(Path(root) / 'spend')
    def audits():
        with store.connection() as db:
            return [dict(r) for r in db.execute("SELECT target,detail FROM audit WHERE action='claude_spend_guard'")]

    store.add_chat_usage('a1', 'm', 'high', 'ok', {}, provider='claude', cost_micros=CLAUDE_SOFT_LIMIT - 1)
    assert audits() == [] and not context_read.read_context(store, body()).response['claude_spend_guard']
    store.add_chat_usage('a2', 'm', 'high', 'ok', {}, provider='claude', cost_micros=1)  # crosses it
    assert len(audits()) == 1  # in the transaction that recorded the cost
    assert context_read.read_context(store, body()).response['claude_spend_guard']
    store.add_chat_usage('a3', 'm', 'high', 'ok', {}, provider='claude', cost_micros=1)
    read_passes.run_passes(store)
    assert len(audits()) == 1  # one statement, idempotent
    with store.connection() as db:  # a cost row another path wrote
        db.execute('DELETE FROM audit WHERE action=?', ('claude_spend_guard',))
        db.execute("INSERT INTO chat_usage(attempt_id,model,effort,status,at) VALUES ('a4','m','h','ok',?)", (cases.CLAIM_MONTH,))
        db.execute("INSERT INTO chat_usage_cost VALUES ('a4','claude',5,NULL)")
    read_passes.run_passes(store)
    assert len(audits()) == 1


# --- the timer ---------------------------------------------------------------------------------------------------------

def test_the_controller_runs_the_pass_through_the_kernel_entry_point_at_start_and_on_a_timer(root, monkeypatch):
    controller, client, store = make(Path(root) / 'timer')
    ran = []
    monkeypatch.setattr(read_passes, 'run_batch', lambda s, name: ran.append(s))
    monkeypatch.setattr(read_passes, 'INTERVAL', 0.01)
    monkeypatch.setattr(read_passes, 'PAUSE', 0)
    handle = Controller(controller.app, controller.settings)

    async def go():
        before = epochs.store_changes()
        task = asyncio.create_task(handle.maintain())
        while len(ran) < 2:
            await asyncio.sleep(0.01)
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        return epochs.store_changes() - before

    assert asyncio.run(go()) >= 2 and ran[0] is store  # each pass moved the counter first
    monkeypatch.undo()
    assert read_passes.INTERVAL <= 600


def test_a_failing_pass_is_logged_by_its_kind_and_tried_again(root, monkeypatch, caplog):
    controller, client, store = make(Path(root) / 'timer-fail')
    calls = []

    def run(store, name):
        calls.append(1)
        raise sqlite3.OperationalError('locked: a secret detail')

    monkeypatch.setattr(read_passes, 'run_batch', run)
    monkeypatch.setattr(read_passes, 'INTERVAL', 0.01)

    async def go():
        task = asyncio.create_task(Controller(controller.app, controller.settings).maintain())
        while len(calls) < 2:
            await asyncio.sleep(0.01)
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)

    with caplog.at_level(logging.WARNING):
        asyncio.run(go())
    assert any('OperationalError' in r.getMessage() for r in caplog.records)
    assert not any('secret detail' in r.getMessage() for r in caplog.records)
