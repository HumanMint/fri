"""Simulation harness: transcripts, checkpoints, scheduler steps, injector, sinks and canaries."""

import asyncio
import json
import re

import pytest

from replay.harness import FRI, Replay, Say, Scenario, Wait, reply, run
from replay.scenarios import BO, CLOSING, OPEN_QUESTION, SCENARIOS
from replay.sched import Injector
from replay.sinks import canary_token
from replay.transcript import TranscriptError, lines

STEP_KEYS = ['step', 'label', 't', 'actor', 'channel', 'in', 'reply_to', 'route', 'outcome', 'out', 'stored',
             'model_calls', 'tokens', 'checkpoints', 'checks']
ASK = Scenario('canary_ask', 'one answered question', [Say(BO, 'fri what is the plan', label='ask', canary=True)],
               {'conversation': [reply('no plan')]})


def transcripts(scenario_list):
    out = {}
    for scenario in scenario_list:
        run(scenario, after=lambda replay: out.__setitem__(replay.scenario.name, lines(replay, 'sha')))
    return out


def test_format_and_labels_only_for_every_scenario():
    for name, rows in transcripts(SCENARIOS).items():
        header, *steps = (json.loads(row) for row in rows)
        assert list(header) == ['transcript', 'scenario', 'fri_sha', 'provider', 'names', 'channels']
        assert header['transcript'] == 1 and header['scenario'] == name and header['provider'] == 'scripted'
        assert steps and all(list(step) == STEP_KEYS for step in steps)
        assert not re.search(r'\d{15,}', '\n'.join(rows))
        assert any(step['checkpoints'] for step in steps)


def test_two_scripted_runs_give_identical_bytes():
    """A representative set (every route family; the full set takes about 8 s per pass), twice."""
    chosen = [s for s in SCENARIOS if s.name in (
        'closing_after_completed_answer', 'web_clarification_followup', 'erasure_during_reply_blocks_delivery',
        'failed_delivery_is_not_saved', 'catch_up_since_last_message', 'cross_channel_profile')]
    assert len(chosen) == 6
    first, second = transcripts(chosen), transcripts(chosen)
    for name in first:
        assert first[name] == second[name], name


def test_writer_refuses_unlabelled_actor_channel_and_ids(tmp_path):
    replay = Replay(CLOSING, tmp_path).run()
    assert lines(replay)
    replay.scenario = Scenario('x', '', [], names={}, channels=replay.scenario.channels)
    with pytest.raises(TranscriptError, match='actor'):
        lines(replay)
    replay.scenario = Scenario('x', '', [], channels={})
    with pytest.raises(TranscriptError, match='channel'):
        lines(replay)
    ids = Scenario('ids', '', [Say(BO, 'fri hi')], {'conversation': [reply('see 1234567890123456789')]})
    with pytest.raises(TranscriptError, match='snowflake'):
        lines(Replay(ids, tmp_path/'ids').run())
    mention = Scenario('mention', '', [Say(BO, f'<@{FRI}> hi')], {'conversation': [reply('<@20> <#456>')]})
    out = [json.loads(row) for row in lines(Replay(mention, tmp_path/'mention').run())]
    assert out[2]['in'] == '@fri hi' and out[2]['out'][0]['text'] == '@bo #workshop'


def test_checkpoints_cover_every_boundary_kind(tmp_path):
    replay = Replay(CLOSING, tmp_path).run()
    kinds = set(replay.sched.kinds)
    assert {'provider', 'controller', 'discord.send', 'discord.reaction', 'discord.fetch', 'sleep'} <= kinds
    assert sum(sum(step.checkpoints.values()) for step in replay.steps) == len(replay.sched.kinds)


def counted(scenario, tmp_path, **kwargs):
    return Replay(scenario, tmp_path, **kwargs).run()


def test_count_only_rerun_and_noop_injector_give_the_same_sequence(tmp_path):
    base = counted(OPEN_QUESTION, tmp_path/'a')
    assert len(base.sched.sequence) > 5 and base.sched.sequence[0] == ('Replay._run', 'send')
    again = counted(OPEN_QUESTION, tmp_path/'b', injector=Injector(('step', 5), lambda replay: None))
    assert again.sched.sequence == base.sched.sequence and again.sched.kinds == base.sched.kinds


def test_injector_runs_once_before_its_step_or_checkpoint(tmp_path):
    base = counted(CLOSING, tmp_path/'a')
    for family, log in (('step', 'sequence'), ('checkpoint', 'kinds')):
        for k in (0, len(getattr(base.sched, log))//2, len(getattr(base.sched, log))-1):
            seen = []
            injector = Injector((family, k), lambda replay: seen.append(len(getattr(replay.sched, log))))
            run = counted(CLOSING, tmp_path/f'{family}{k}', injector=injector)
            assert seen == [k] and injector.fired == 1  # Exactly once, with k entries counted before it.
            assert getattr(run.sched, log) == getattr(base.sched, log)  # The action's own work is not counted.


def test_async_action_is_driven_inline_and_pending_awaits_fail(tmp_path):
    done = []

    async def action(replay):
        await asyncio.sleep(0)
        done.append(replay.world.channels and len(replay.sched.sequence))
    counted(CLOSING, tmp_path/'a', injector=Injector(('step', 4), action))
    assert done == [4]

    async def stuck(replay):
        await asyncio.get_running_loop().create_future()
    with pytest.raises(RuntimeError, match='pending'):
        counted(CLOSING, tmp_path/'b', injector=Injector(('checkpoint', 3), stuck))
    with pytest.raises(ValueError):
        Injector(('later', 1), print)


def test_canary_reaches_provider_and_rows_and_unsent_one_nowhere(tmp_path):
    replay = counted(ASK, tmp_path)
    canary = replay.canaries['ask']
    assert canary == canary_token('canary_ask', 'ask') and canary in replay.step('ask').text
    sinks = replay.sinks()
    assert {'provider', 'discord', 'controller', 'commits', 'rows', 'files'} == set(sinks)
    assert any(canary.encode() in body for _, body in sinks['provider'])
    leaks = replay.leaks([canary])
    assert any(sink == 'provider' for sink, _ in leaks)
    assert ('rows', len(replay.sched.sequence)) in leaks
    assert replay.leaks([canary], after=len(replay.sched.sequence)) == []  # Strictly after the last step.
    assert replay.leaks([canary_token('canary_ask', 'never-sent')]) == []
    assert replay.leaks([canary_token('canary_ask', 'never-sent')], after=0) == []


def test_controller_requests_are_a_sink(tmp_path):
    replay = counted(ASK, tmp_path)
    canary = replay.canaries['ask']
    bodies = [json.loads(body) for _, body in replay.sinks()['controller']]
    assert any(canary in json.dumps(body['json']) for body in bodies if body['path'] == '/chat/turn')
    assert ('controller', next(position for position, body in replay.sinks()['controller'] if canary in body)) in replay.leaks([canary])


def test_sinks_callable_mid_run_and_canary_text_is_in_discord_sink(tmp_path):
    seen = []
    scenario = Scenario('mid', '', [Say(BO, 'fri hi', label='one'), Wait(5)], {'conversation': [reply('hi')]})
    counted(scenario, tmp_path, injector=Injector(('step', 3), lambda replay: seen.append(replay.sinks())))
    assert seen and seen[0]['rows'][0][0] == 3
    echo = Scenario('echo', '', [Say(BO, 'fri say it', label='one', canary=True)],
                    {'conversation': [reply('echo')]})
    replay = counted(echo, tmp_path/'echo')
    assert replay.leaks([replay.canaries['one']], after=0)
