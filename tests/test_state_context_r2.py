"""`/chat/context` as a pure read, correction round 2 (fri #478, Sol round 1): each finding as a test that failed on the
round-1 head. Synthetic stores at a frozen clock (tests/state_context_cases.py); where the base handler's bytes decide it,
the store is a golden recorded on the base (tests/golden/state_context.json, run by test_state_context_read.py)."""

import asyncio
import calendar
import dataclasses
import json
import threading
import time
from types import SimpleNamespace
from unittest.mock import patch

import pytest
import state_context_cases as cases
from state_context_cases import ALL, DM, T0
from state_world import CONVERSATION, GUILD, USER, body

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


@pytest.fixture
def root(tmp_path):
    return tmp_path


def world(root, name):
    builder, conversation, _ = cases.cases()[name]
    return cases.build(root, name, builder, conversation, None)


class Ticking:
    """A clock that moves on each look at it, so a part that reads it later than another sees a later time."""

    def __init__(self, now, step):
        self.now, self.step = now, step

    def __call__(self):
        now, self.now = self.now, self.now + self.step
        return now


# --- finding 1: each part reads the clock at its own query ---------------------------------------------------------------

def test_a_pending_question_that_expires_before_its_query_is_not_returned(root):
    """The base evaluated the question's TTL at the pending read, after the parts before it had run: on the line at the
    first, past it at the pending query. Through the route, so the base answers it too."""
    _, _, client, _ = world(root, 'pending_on_the_line')

    def pending():
        return json.loads(cases.route(client, **cases.scope(CONVERSATION, **ALL))['text'])['pending']

    assert pending() is not None  # still there on the line
    with patch.object(time, 'time', Ticking(T0, 1.0)):
        assert pending() is None


# --- finding 2: one order of transitions, in the read and in the pass ----------------------------------------------------

def test_the_passes_apply_their_transitions_in_the_reads_order():
    assert tuple(read_passes.STEPS) == context_read.ORDER


@pytest.mark.parametrize('name', sorted(cases.cases()))
def test_read_then_passes_then_read_gives_the_same_bytes_for_every_flag_set(root, name):
    """What makes a read that overlaps a pass harmless: the pass changes the rows, never what they say."""
    _, _, _, store = world(root, name)
    conversation = cases.cases()[name][1]
    requests = [body(conversation_id=conversation, **flags) for flags in cases.FLAGS]
    before = [context_read.read_context(store, r) for r in requests]
    read_passes.run_passes(store)
    after = [context_read.read_context(store, r) for r in requests]
    assert [r.response for r in after] == [r.response for r in before]
    read_passes.run_passes(store)
    assert [context_read.read_context(store, r).response for r in requests] == [r.response for r in before]


# --- finding 4: the spend guard's audit belongs to the period of the spend -----------------------------------------------

NOV_END = calendar.timegm((2026, 11, 30, 23, 59, 59))
DEC_START = calendar.timegm((2026, 12, 1, 0, 0, 0))


def audits(store):
    with store.connection() as db:
        return db.execute("SELECT target FROM audit WHERE action='claude_spend_guard' ORDER BY target").fetchall()


def test_a_cost_stamped_before_midnight_that_takes_the_month_to_its_limit_is_audited_for_that_month(root):
    _, _, _, store = world(root, 'public')
    stamps = iter([NOV_END])
    with patch.object(time, 'time', lambda: next(stamps, DEC_START)):  # the row's stamp, then the next second
        store.add_chat_usage('a-end', 'm', 'high', 'ok', {}, provider='claude', cost_micros=CLAUDE_SOFT_LIMIT)
    assert [r[0] for r in audits(store)] == ['2026-11']


def test_a_period_missed_at_rollover_is_audited_by_the_first_pass_after(root, frozen):
    _, _, _, store = world(root, 'public')
    frozen.clock.now = NOV_END - 29
    with store.connection() as db:  # recorded through a path that doesn't audit
        db.execute("INSERT INTO chat_usage(attempt_id,model,effort,status,at) VALUES ('a-other','m','high','ok',?)",
                   (frozen.clock.now,))
        db.execute("INSERT INTO chat_usage_cost VALUES ('a-other','claude',?,NULL)", (CLAUDE_SOFT_LIMIT,))
    frozen.clock.now = DEC_START + 10
    read_passes.run_passes(store)
    assert [r[0] for r in audits(store)] == ['2026-11']
    read_passes.run_passes(store)
    assert [r[0] for r in audits(store)] == ['2026-11']  # one row per period


# --- finding 5: the facade keeps the route's validation and its service gate ----------------------------------------------

def read_through_the_facade(controller, request):
    return asyncio.run(State(controller).chat.context_evidence(request, Audience.server(), lambda channel: None))


def test_the_facade_refuses_a_copied_request_the_route_would_refuse(root):
    _, controller, client, _ = world(root, 'public')
    answer = client.post('/chat/context', headers={'Authorization': 'Bearer ' + cases.FRI},
                         json={**body().model_dump(mode='json'), 'profiles': 2})
    assert answer.status_code == 422
    with pytest.raises(ContextRefused) as caught:
        read_through_the_facade(controller, body().model_copy(update={'profiles': 2}))
    assert caught.value.status == 422


def test_the_facade_refuses_when_the_fri_credential_is_not_set(root):
    _, controller, _, _ = world(root, 'public')
    open_door = SimpleNamespace(settings=dataclasses.replace(controller.settings, fri_token=''), app=controller.app)
    with pytest.raises(ContextRefused) as caught:
        read_through_the_facade(open_door, body())
    assert caught.value.status == 401


# --- finding 7: the second half takes ids, with no selection window; `used` is what was emitted ----------------------

def test_an_exchange_elsewhere_still_projects_by_its_id_after_the_selection_window(root):
    _, _, _, store = world(root, 'public')
    with store.connection(read=True) as db:
        ids = context_read.elsewhere_ids(db, T0, GUILD, CONVERSATION, USER)
        assert ids and context_read.elsewhere_rows(db, T0, GUILD, CONVERSATION, USER, ids, False)
        later = T0 + 13 * 3600  # the 12 hours selected within, passed; the 7 days the exchange is kept, not
        assert len(context_read.elsewhere_rows(db, later, GUILD, CONVERSATION, USER, ids, False)) == len(ids)


def test_a_held_draft_is_in_neither_the_response_nor_the_ids_used(root):
    _, _, _, store = world(root, 'workspace')
    read = context_read.read_context(store, body(**ALL))
    titles = [item['title'] for item in read.response['loops']['saved_work']]
    with store.connection() as db:
        used = {db.execute('SELECT title FROM fri_work WHERE id=?', (id,)).fetchone()[0]
                for id in read.used['loops']['saved_work']}
    assert 'depends on a held summary' not in titles and 'depends on a held summary' not in used
    assert titles and len(read.used['loops']['saved_work']) == len(titles)


def test_a_held_reminder_is_not_among_the_ids_used(root):
    _, _, _, store = world(root, 'reminder_held_dependency')
    read = context_read.read_context(store, body(conversation_id=DM, **ALL))
    assert len(read.used['loops']['reminders']) == len(read.response['loops']['reminders'])
    assert not {'r-scheduled', 'r-claimed-live'} & set(read.used['loops']['reminders'])
