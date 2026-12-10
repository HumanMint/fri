"""Offline end-to-end replay checks: real handler and controller, scripted provider, synthetic Discord."""

import json

import pytest

from replay.harness import Say, Scenario, UnscriptedCall, failures, run
from replay.scenarios import ERASURE, SCENARIOS


def preconditions(report):
    problems = failures([report])
    if problems:
        raise RuntimeError(problems)


@pytest.mark.parametrize('scenario', SCENARIOS, ids=lambda s: s.name)
def test_scenario_routes_and_checks(scenario, tmp_path):
    report = run(scenario, tmp_path)
    preconditions(report)
    json.dumps(report)


def test_manifests_and_routes_never_copy_member_text(tmp_path):
    report = run(ERASURE, tmp_path)
    recorded = json.dumps([{key: step[key] for key in ('model', 'route', 'controller_paths')}
                           for step in report['steps']])
    assert 'denver' not in recorded and 'moving' not in recorded
    assert report['prompt_versions'] and report['tokens']['input_tokens'] > 0


def test_unscripted_model_call_fails_loudly(tmp_path):
    scenario = Scenario('unscripted', 'A model call nobody scripted.', [Say(20, 'fri yo', label='yo')])
    with pytest.raises(UnscriptedCall, match='unscripted conversation model call'):
        run(scenario, tmp_path)
