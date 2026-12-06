"""Order and refusal witnesses from the last two rounds of #478."""

import asyncio
import json
import threading

import pytest
import state_context_cases as cases
from state_world import FRIEND, USER, body, raw
from test_state_context_evidence import everyone, rebuild

from fri.kernel import epochs
from fri.kernel.audience import Audience
from fri.kernel.ids import ConversationId, UserId
from fri.state.errors import ContextRefused
from fri.state.facade import State
from fri.state.fri_member_summary import RETIRED

GOLDENS = json.loads(cases.GOLDEN.read_text())
PRIVATE = Audience.dm(UserId(USER), ConversationId(cases.DM))


@pytest.mark.parametrize('via', ['http', 'facade'])
def test_first_and_second_flagless_reads_match_trunk(tmp_path, via):
    with cases.Frozen():
        _, controller, client, store = cases.build(
            tmp_path, 'flagless_twice', cases.exchange_both_lapsed, cases.DM, None)
        scope = cases.scope(cases.DM, **cases.FLAGS[0])

        def read():
            if via == 'http':
                return cases.route(client, **scope)
            ev = asyncio.run(State(controller).chat.context_evidence(body(**scope), PRIVATE, everyone))
            return {'status': 200, 'text': cases.ANSWER_KEY.sub(
                'turn:KEY', json.dumps(rebuild(ev), ensure_ascii=False, separators=(',', ':')))}

        first = read()
        with store.connection() as db:
            persisted = db.execute(
                "SELECT reply,answer_retired FROM chat_turns WHERE input='what did sam mean'").fetchone()
        second = read()
    assert (first, second) == (GOLDENS['flagless_twice']['t1'], GOLDENS['flagless_twice']['t2'])
    assert tuple(persisted) == (RETIRED, 1)


def test_two_reads_match_trunk_across_a_lapse(tmp_path):
    with cases.Frozen() as frozen:
        _, _, client, _ = cases.build(tmp_path, 'lapse_between', cases.lapse_between_reads, cases.DM, None)
        first = cases.route(client, **cases.scope(cases.DM, **cases.FLAGS[0]))
        frozen.clock.now = cases.LATE_AT
        second = cases.route(client, **cases.scope(cases.DM, **cases.ALL))
    assert (first, second) == (GOLDENS['lapse_between']['t1'], GOLDENS['lapse_between']['t2'])


def test_the_facade_refuses_with_the_routes_whole_400_detail(tmp_path):
    with cases.Frozen():
        _, controller, client, _, req = cases.mention_case(tmp_path)
        req['source'] = {**req['source'], 'user_id': FRIEND}
        answer = raw(client, **req)
        assert answer.status_code == 400
        with pytest.raises(ContextRefused) as caught:
            asyncio.run(State(controller).chat.context_evidence(body(**req), Audience.server(), lambda _: None))
    assert (caught.value.status, str(caught.value)) == (400, answer.json()['detail'])


def test_overlapping_facade_reads_complete_after_one_reader_is_cancelled(tmp_path, monkeypatch):
    with cases.Frozen():
        _, controller, _, store = cases.build(tmp_path, 'dm', cases.nothing, cases.DM, None)
        chat = State(controller).chat
        request = body(conversation_id=cases.DM, **cases.FLAGS[0])
        real = store.chat_context

        async def go():
            loop = asyncio.get_running_loop()
            started, finished = asyncio.Event(), asyncio.Event()
            release = threading.Event()

            def held(*args):
                if started.is_set():
                    return real(*args)
                loop.call_soon_threadsafe(started.set)
                try:
                    assert release.wait(10)
                    return real(*args)
                finally:
                    loop.call_soon_threadsafe(finished.set)

            monkeypatch.setattr(store, 'chat_context', held)
            cancelled = asyncio.create_task(chat.context_evidence(request, PRIVATE, everyone))
            try:
                await asyncio.wait_for(started.wait(), 5)
                cancelled.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await asyncio.wait_for(cancelled, 5)
                assert not finished.is_set()
                before = epochs.store_changes()
                results = await asyncio.wait_for(asyncio.gather(
                    *(chat.context_evidence(request, PRIVATE, everyone) for _ in range(8))), 5)
                assert all(ev.turns for ev in results)
                assert epochs.store_changes() == before
            finally:
                release.set()
                await asyncio.wait_for(finished.wait(), 5)
            assert rebuild(await chat.context_evidence(request, PRIVATE, everyone)) == rebuild(results[0])

        asyncio.run(go())
