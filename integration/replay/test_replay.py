"""Offline end-to-end replay checks: real handler and controller, scripted provider, synthetic Discord."""

import pytest

from replay.harness import Say, Scenario, UnscriptedCall, failures, run
from replay.scenarios import SCENARIOS


@pytest.mark.parametrize('scenario', SCENARIOS, ids=lambda s: s.name)
def test_scenario_routes_and_checks(scenario, tmp_path):
    assert not failures(run(scenario, tmp_path))


def test_unscripted_model_call_fails_loudly(tmp_path):
    scenario = Scenario('unscripted', 'A model call nobody scripted.', [Say(20, 'fri yo', label='yo')])
    with pytest.raises(UnscriptedCall, match='unscripted conversation model call'):
        run(scenario, tmp_path)
