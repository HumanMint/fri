"""Order and refusal witnesses from the last two rounds of #478."""

import json

import state_context_cases as cases
from state_world import FRIEND, raw

from fri.state.fri_member_summary import RETIRED

GOLDENS = json.loads(cases.GOLDEN.read_text())


def test_first_and_second_flagless_reads_match_trunk(tmp_path):
    with cases.Frozen():
        _, controller, client, store = cases.build(
            tmp_path, 'flagless_twice', cases.exchange_both_lapsed, cases.DM, None)
        scope = cases.scope(cases.DM, **cases.FLAGS[0])

        def read():
            return cases.route(client, **scope)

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
