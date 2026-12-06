"""`/chat/context` as a pure read, correction round 3 (fri #478, Sol round 2): each finding as a test that failed on the
round-2 head (fd3a576). Synthetic stores at a frozen clock (tests/state_context_cases.py); where trunk's bytes decide it, the
store is a golden recorded on trunk e69d594 (tests/golden/state_context.json, run by test_state_context_read.py)."""

import asyncio
import calendar
import itertools
import json
import shutil
import threading
from pathlib import Path

import pytest
import state_context_cases as cases
from fastapi import HTTPException
from state_context_cases import ALL, DM, FRIEND, T0
from state_world import CONVERSATION, GUILD, body

from fri.kernel import epochs
from fri.kernel.audience import Audience
from fri.state import context_read, read_passes
from fri.state.errors import ContextRefused
from fri.state.facade import State
from fri.state.store import CLAUDE_SOFT_LIMIT


@pytest.fixture(autouse=True)
def frozen():
    with cases.Frozen() as f:
        yield f


@pytest.fixture(autouse=True)
def loop_epochs(monkeypatch):
    source = epochs.MemoryEpochs()
    monkeypatch.setattr(epochs, '_source', source)
    monkeypatch.setattr(epochs, '_thread', threading.get_ident())
    return source


def world(root, name):
    builder, conversation, _ = cases.cases()[name]
    return cases.build(root, name, builder, conversation, None)


def audits(store):
    with store.connection() as db:
        return [r[0] for r in db.execute("SELECT target FROM audit WHERE action='claude_spend_guard' ORDER BY target")]


# --- B1: a month is [start, next start) as the stored float sees it ------------------------------------------------------

FRACTION = calendar.timegm((2026, 11, 30, 23, 59, 59)) + 0.9999  # SQLite's strftime rounds this into December
DEC_START = float(calendar.timegm((2026, 12, 1, 0, 0, 0)))


def test_a_cost_in_the_last_fraction_of_november_is_audited_and_guarded_for_november(tmp_path, frozen):
    _, _, _, store = world(tmp_path, 'public')
    frozen.clock.now = FRACTION
    store.add_chat_usage('a-last', 'm', 'high', 'ok', {}, provider='claude', cost_micros=CLAUDE_SOFT_LIMIT)
    assert audits(store) == ['2026-11']
    assert context_read.read_context(store, body()).response['claude_spend_guard'] is True  # still November
    frozen.clock.now = DEC_START
    assert context_read.read_context(store, body()).response['claude_spend_guard'] is False
    read_passes.run_passes(store)
    assert audits(store) == ['2026-11']  # no December audit for spend that was November's
    frozen.clock.now = DEC_START + 5
    store.add_chat_usage('a-dec', 'm', 'high', 'ok', {}, provider='claude', cost_micros=CLAUDE_SOFT_LIMIT)
    assert audits(store) == ['2026-11', '2026-12']  # a real December crossing still gets its own row


def test_the_pass_audits_a_cost_another_path_stamped_in_the_last_fraction_in_its_own_month(tmp_path, frozen):
    _, _, _, store = world(tmp_path, 'public')
    with store.connection() as db:
        db.execute("INSERT INTO chat_usage(attempt_id,model,effort,status,at) VALUES ('c-last','m','high','ok',?)", (FRACTION,))
        db.execute("INSERT INTO chat_usage_cost VALUES ('c-last','claude',?,NULL)", (CLAUDE_SOFT_LIMIT,))
    frozen.clock.now = DEC_START + 30
    read_passes.run_passes(store)
    assert audits(store) == ['2026-11']
    assert context_read.read_context(store, body()).response['claude_spend_guard'] is False  # December has no spend


def test_one_helper_gives_a_months_bounds_as_utc_epoch_floats():
    start, nxt = context_read.month_bounds(FRACTION)
    assert (start, nxt) == (float(calendar.timegm((2026, 11, 1, 0, 0, 0))), DEC_START)
    assert context_read.month_bounds(DEC_START)[0] == DEC_START
    assert context_read.month_bounds(calendar.timegm((2026, 12, 31, 23, 59, 59)) + .5)[1] == float(
        calendar.timegm((2027, 1, 1, 0, 0, 0)))


# --- B2, B3: trunk's goldens for the late reminder and the held-and-lapsed draft are in test_state_context_read.py ---------
# (reminder_late_live, reminder_late_expired, draft_held_and_lapsed, reminder_held_and_lapsed). What follows is what they
# can't say: the read's projection checked against the pinned code that the passes call.

STATES = [('pending', T0 - 100, 0), ('pending', T0 - 1000, 0), ('scheduled', T0 - 100, 0), ('claimed', T0 - 100, T0 + 30),
          ('claimed', T0 - 100, T0 - 1), ('sending', T0 - 100, T0 + 30), ('sending', T0 - 100, T0 - 1)]
MATRIX = list(itertools.product(STATES, (T0 + cases.DAY, T0 - 1), (False, True), (False, True)))


def matrix_builder(state, expires, early, held):
    state, created, lease = state

    def build(store, client):
        cases.lapsed_friend(store)  # the friend's lapsed
        cases.reminder(store, 'r-x', state, body='the words', created=created, lease_until=lease, expires=expires, due=T0 - 5)
        cases.depend(store, 'fri_reminder_dependencies', 'r-x', FRIEND)
        if early:  # the member's own exchange drew on it: the read finds the lapse before the loops
            cases.sql(store, "UPDATE chat_turns SET summary_dependencies=? WHERE input='what did sam mean'",
                      json.dumps([{'user_id': FRIEND, 'generation': 0}]))
        if held:  # and on a second summary that is held back
            cases.many(store, ('INSERT INTO fri_member_summary_generations VALUES (?,?,0)', GUILD, '404'),
                       ('INSERT INTO fri_member_summaries VALUES (?,?,?,0,?,?,?,?)', GUILD, '404', 'held', '[]', '[]', T0 - 10, T0 - 10))
            cases.hold(store, '404')
            cases.depend(store, 'fri_reminder_dependencies', 'r-x', '404')
    return build


@pytest.mark.parametrize('state,expires,early,held', MATRIX, ids=lambda v: str(v)[:24])
def test_the_projection_of_a_reminder_is_what_the_pinned_transitions_leave(tmp_path, state, expires, early, held):
    """Trunk's order: a lapse found before the loops drops the summary, then the prune runs; one found in the loops is found
    after the prune. Both are run with the pinned code on a copy, and the stored rows that are left are read."""
    from fri.state.fri_member_summary import lapsed
    from fri.state.fri_social_store import Social
    folder, _, _, store = cases.build(tmp_path, 'x', matrix_builder(state, expires, early, held), DM, None)
    simulated = Path(tmp_path) / (folder.name + '-sim')
    simulated.mkdir()
    shutil.copy(folder / 'ctx.sqlite3', simulated / 'ctx.sqlite3')
    _, _, copy = cases.open_copy(simulated / 'ctx.sqlite3')
    with copy.connection() as db:
        db.execute('BEGIN IMMEDIATE')
        if early:
            lapsed(db, GUILD, FRIEND)
            Social.prune(db)
        else:
            Social.prune(db)
            lapsed(db, GUILD, FRIEND)
    want = context_read.read_context(copy, body(conversation_id=DM, **ALL)).response['loops']['reminders']
    got = context_read.read_context(store, body(conversation_id=DM, **ALL)).response['loops']['reminders']
    assert got == want


@pytest.mark.parametrize('factory', [cases.mention_case, cases.expired_mention], ids=['mention', 'mention_expired'])
def test_a_mention_read_is_the_same_before_and_after_a_pass(tmp_path, factory):
    _, _, _, store, request = factory(tmp_path)

    def read():
        try:
            return context_read.read_context(store, body(**request)).response
        except HTTPException as refusal:
            return refusal.status_code, refusal.detail

    first = read()
    read_passes.run_passes(store)
    assert read() == first
    read_passes.run_passes(store)
    assert read() == first


# --- B5: the facade refuses with the route's whole 422 detail ----------------------------------------------------------------

@pytest.mark.parametrize('change', [{'profiles': 2}, {'guild_id': 5}], ids=['profiles', 'guild_id'])
def test_the_facade_refuses_with_the_routes_whole_422_detail(tmp_path, change):
    _, controller, client, _ = world(tmp_path, 'public')
    answer = client.post('/chat/context', headers={'Authorization': 'Bearer ' + cases.FRI},
                         json={**body().model_dump(mode='json'), **change})
    assert answer.status_code == 422
    with pytest.raises(ContextRefused) as caught:
        asyncio.run(State(controller).chat.context_evidence(body().model_copy(update=change), Audience.server(), lambda c: None))
    assert caught.value.status == 422 and caught.value.args[0] == answer.json()['detail']
    assert answer.json()['detail'][0]['loc'][0] == 'body'


# --- should-fix: one clock sample for both halves of a part -----------------------------------------------------------------

@pytest.mark.parametrize('name,conversation,column,first,second', [
    ('reminders', DM, ('fri_reminders', 'lease_until', "id='r-claimed-live'"), 'reminder_ids', 'reminder_rows'),
    ('workspace', CONVERSATION, ('fri_work', 'expires', "id='w-live'"), 'work_ids', 'work_rows'),
    ('plans', CONVERSATION, ('fri_plans', 'expires', "id='p-open'"), 'plan_ids', 'plan_rows'),
], ids=['reminders', 'work', 'plans'])
def test_the_two_halves_of_a_part_judge_at_the_same_instant(tmp_path, frozen, monkeypatch, name, conversation, column, first, second):
    _, _, _, store = world(tmp_path, name)
    table, field, where = column
    cases.sql(store, f'UPDATE {table} SET {field}=? WHERE {where}', T0 + 30)  # a promise that runs out 30 s on
    request = body(conversation_id=conversation, **ALL)
    baseline = context_read.read_context(store, request).response
    real_first, real_second = getattr(context_read, first), getattr(context_read, second)

    def a(*args, **kwargs):  # time passes between the halves, and is put back after, so no other part notices
        out = real_first(*args, **kwargs)
        frozen.clock.now += 60
        return out

    def b(*args, **kwargs):
        out = real_second(*args, **kwargs)
        frozen.clock.now -= 60
        return out

    monkeypatch.setattr(context_read, first, a)
    monkeypatch.setattr(context_read, second, b)
    assert context_read.read_context(store, request).response == baseline


def test_no_second_half_has_a_default_that_reads_the_clock():
    import inspect
    for name in ('turn_rows', 'note_rows', 'research_rows', 'elsewhere_rows', 'reminder_rows', 'work_rows', 'plan_rows'):
        parameters = inspect.signature(getattr(context_read, name)).parameters
        assert 'now' in parameters and parameters['now'].default is inspect.Parameter.empty, name


# --- should-fix: the plans' five-card cap is in the first half ---------------------------------------------------------------

def test_the_plans_cap_is_in_their_first_half_and_their_second_projects_every_id_given(tmp_path):
    _, _, _, store = world(tmp_path, 'public')
    for n in range(8):
        cases.plan(store, f'p-{n}', 'open', created=T0 - n)
    with store.connection(read=True) as db:
        ids = context_read.plan_ids(db, T0, GUILD, cases.USER, cases.CHANNEL)
        assert len(ids) == 5
        every = [row[0] for row in db.execute('SELECT id FROM fri_plans ORDER BY created DESC')]
        assert len(context_read.plan_rows(db, T0, GUILD, cases.USER, cases.CHANNEL, every)) == len(every) == 8


# --- the pass in batches (the lead's measurement): each batch preserves the read, and the summaries' drops are bounded ----------

@pytest.mark.parametrize('name', sorted(cases.cases()))
def test_every_batch_of_the_pass_leaves_the_read_as_it_was(tmp_path, name):
    """A read between two batches (the timer lets one in) sees the same bytes as one before the pass and one after it."""
    _, _, _, store = world(tmp_path, name)
    conversation = cases.cases()[name][1]
    requests = [body(conversation_id=conversation, **flags) for flags in (cases.FLAGS[-1], cases.FLAGS[0])]
    before = [context_read.read_context(store, r).response for r in requests]
    for step in context_read.ORDER:
        while read_passes.run_batch(store, step):
            assert [context_read.read_context(store, r).response for r in requests] == before, step
        assert [context_read.read_context(store, r).response for r in requests] == before, step


def test_the_summaries_are_dropped_a_bounded_batch_at_a_time(tmp_path, monkeypatch):
    _, _, _, store = world(tmp_path, 'public')
    monkeypatch.setattr(read_passes, 'BATCH', 3)
    with store.connection() as db:
        for n in range(8):
            db.execute('INSERT INTO fri_member_summary_generations VALUES (?,?,0)', (GUILD, f'7{n}'))
            db.execute('INSERT INTO fri_member_summaries VALUES (?,?,?,0,?,?,?,?)', (GUILD, f'7{n}', 'old', '[]', '[]', T0 - 31 * cases.DAY, T0))
    request = body(**ALL)
    before = context_read.read_context(store, request).response
    sizes = []
    while True:
        more = read_passes.run_batch(store, 'summaries')
        with store.connection() as db:
            sizes.append(db.execute("SELECT count(*) FROM fri_member_summaries WHERE user_id LIKE '7_'").fetchone()[0])
        assert context_read.read_context(store, request).response == before
        if not more:
            break
    assert sizes == [5, 2, 0]  # 3, 3 and 2: the last batch ran out before its bound


def test_the_pass_reconciles_this_month_and_the_last_and_nothing_older(tmp_path, frozen):
    _, _, _, store = world(tmp_path, 'public')
    frozen.clock.now = DEC_START + 30
    with store.connection() as db:
        for n, at in enumerate((calendar.timegm((2026, 9, 15, 0, 0, 0)), calendar.timegm((2026, 11, 15, 0, 0, 0)))):
            db.execute("INSERT INTO chat_usage(attempt_id,model,effort,status,at) VALUES (?,?,?,?,?)", (f'o{n}', 'm', 'high', 'ok', at))
            db.execute("INSERT INTO chat_usage_cost VALUES (?,?,?,NULL)", (f'o{n}', 'claude', CLAUDE_SOFT_LIMIT))
    read_passes.run_passes(store)
    assert audits(store) == ['2026-11']
