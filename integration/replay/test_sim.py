"""Simulation harness: transcripts, checkpoints, scheduler steps, injector, sinks and canaries."""

import asyncio
import json
import os
import re
import sqlite3
from pathlib import Path

import discord
import httpx
import pytest

from replay.harness import (
    CONFIGURED,
    FRI,
    GUILD,
    FailNextDelivery,
    Inspect,
    Replay,
    Say,
    Scenario,
    UnscriptedCall,
    Wait,
    failures,
    reply,
    run,
)
from replay.scenarios import BO, CLOSING, OPEN_QUESTION, SCENARIOS
from replay.sched import Injector
from replay.sinks import canary_token, find, plain
from replay.transcript import TranscriptError, lines

STEP_KEYS = ['step', 'label', 't', 'actor', 'channel', 'in', 'reply_to', 'route', 'outcome', 'out', 'stored',
             'model_calls', 'tokens', 'checkpoints', 'checks']
ASK = Scenario('canary_ask', 'one answered question', [Say(BO, 'fri what is the plan', label='ask', canary=True)],
               {'conversation': [reply('no plan')]})


def transcripts(scenario_list, sinks=False):
    """{scenario: transcript lines}, or with sinks=True {scenario: (lines, log and sink items before cancellation)}."""
    out = {}
    for scenario in scenario_list:
        run(scenario, after=lambda replay: out.__setitem__(replay.scenario.name, (
            lines(replay, 'abcdef1'), replay.ordered()) if sinks else lines(replay, 'abcdef1')))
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
    first, second = transcripts(chosen, sinks=True), transcripts(chosen, sinks=True)
    for name in first:
        assert first[name] == second[name], name  # Transcript, and the log and sink bytes before cancellation.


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
    assert {'provider', 'controller', 'discord', 'rows', 'files'} == set(sinks)
    assert any(canary.encode() in body for _, body in sinks['provider'])
    leaks = replay.leaks([canary])
    assert {'provider', 'controller'} <= {sink for sink, _ in leaks}
    assert ('rows', replay.sched.events) in leaks  # The final snapshot.
    assert replay.leaks([canary], after=replay.sched.events) == []  # Strictly after the last event.
    with pytest.raises(RuntimeError, match='no injection'):
        replay.leaks([canary], after='injection')
    assert replay.leaks([canary_token('canary_ask', 'never-sent')]) == []
    assert replay.leaks([canary_token('canary_ask', 'never-sent')], after=0) == []


def test_sinks_callable_mid_run_and_canary_text_is_in_discord_sink(tmp_path):
    seen = []
    scenario = Scenario('mid', '', [Say(BO, 'fri hi', label='one'), Wait(5)], {'conversation': [reply('hi')]})
    counted(scenario, tmp_path, injector=Injector(('step', 3), lambda replay: seen.append(replay.sinks())))
    assert seen and seen[0]['rows'][-1][0] <= seen[0]['files'][-1][0]  # The snapshot is the newest item.
    echo = Scenario('echo', '', [Say(BO, 'fri say it', label='one', canary=True)],
                    {'conversation': [reply('echo')]})
    replay = counted(echo, tmp_path/'echo')
    assert replay.leaks([replay.canaries['one']], after=0)


def test_scripted_run_has_no_claude_key(tmp_path):
    seen = []
    counted(CLOSING, tmp_path, injector=Injector(('step', 0), lambda replay: seen.append(
        os.environ['FRI_ANTHROPIC_KEY_FILE'])))
    assert seen and seen[0].startswith(str(tmp_path)) and not os.path.exists(seen[0])


def test_files_and_views_are_recorded_as_bytes(tmp_path):
    import io

    import discord
    view = discord.ui.View()
    view.add_item(discord.ui.Button(label='ok', custom_id='ok'))
    out = json.loads(json.dumps({'file': discord.File(io.BytesIO(b'abc'), filename='a.txt'), 'view': view}, default=plain))
    assert out['file']['filename'] == 'a.txt' and out['file']['data'] == 'abc'
    assert 'ok' in json.dumps(out['view'])


def test_controller_bodies_are_recorded(tmp_path):
    replay = counted(ASK, tmp_path)
    sinks, canary = replay.sinks(), replay.canaries['ask']
    assert any(canary in body for _, body in sinks['controller'])


def test_checkpoint_injection_cutoff_drops_earlier_items(tmp_path):
    base = counted(ASK, tmp_path/'a')
    k = len(base.sched.kinds) - 1
    replay = counted(ASK, tmp_path/'b', injector=Injector(('checkpoint', k), lambda replay: None))
    assert replay.sched.injected_at is not None
    canary = replay.canaries['ask']
    later = replay.leaks([canary], after='injection')
    assert all(p > replay.sched.injected_at for _, p in later)
    assert len(later) < len(replay.leaks([canary]))


def test_injector_that_never_fires_raises(tmp_path):
    with pytest.raises(RuntimeError, match='never reached'):
        counted(CLOSING, tmp_path, injector=Injector(('step', 10**6), lambda replay: None))


def test_send_finishing_during_shutdown_is_recorded(tmp_path):
    token = canary_token('late', 'x')
    late = Inspect('late', lambda r: asyncio.ensure_future(r.world.channels[CONFIGURED].send(token)))
    replay = counted(Scenario('late', '', [Say(BO, 'fri hi'), late], {'conversation': [reply('hi')]}), tmp_path)
    assert [sink for sink, _ in replay.leaks([token])] == ['discord']


def test_canaries_may_be_a_one_shot_iterator(tmp_path):
    replay = counted(Scenario('two', '', [Say(BO, 'fri one'), Wait(60), Say(BO, 'fri two', label='two', canary=True)],
                              {'conversation': [reply('a'), reply('b')]}), tmp_path)
    assert replay.leaks(iter(replay.canaries.values())) == replay.leaks(list(replay.canaries.values())) != []


def test_transcript_rejects_ids_in_any_field_and_a_bad_sha(tmp_path):
    replay = Replay(CLOSING, tmp_path).run()
    with pytest.raises(TranscriptError, match='sha'):
        lines(replay, 'not a sha')
    replay.steps[0].label = 'label-1234567890123456789'  # Every field is scanned, not only message text.
    with pytest.raises(TranscriptError, match='ID-sized'):
        lines(replay, 'abcdef1')


def test_rows_dump_works_under_a_question_mark_root(tmp_path):
    root = tmp_path/'odd?dir'
    replay = Replay(CLOSING, root).run()
    assert replay.sinks()['rows']


CLAUDE_ASK = Scenario('claude_ask', 'one question answered by Claude', [Say(BO, 'fri what is the plan', label='ask',
                      canary=True)], {'conversation': [reply('no plan')]}, claude=True)


def test_claude_turn_goes_through_the_recorder(tmp_path):
    replay = counted(CLAUDE_ASK, tmp_path)
    step, canary = replay.step('ask'), replay.canaries['ask']
    assert [m.get('provider') for m in step.model] == ['claude'] and step.deliveries[0].text == 'no plan'
    provider = [body for _, body in replay.sinks()['provider']]
    assert len(provider) == 1 and canary.encode() in provider[0] and b'"output_config"' in provider[0]


def test_scripted_mode_refuses_a_backend_without_a_script(tmp_path):
    for name, script in (('claude_bare', {}), ('claude_web', {'web': [{'answer': 'a', 'url': 'https://example.test'}]})):
        with pytest.raises(UnscriptedCall, match='unscripted conversation'):
            counted(Scenario(name, '', [Say(BO, 'fri hi')], script, claude=True), tmp_path/name)


def test_claude_scenario_reports_and_transcribes(tmp_path):
    out = []
    report = run(CLAUDE_ASK, after=lambda replay: out.append(lines(replay, 'abcdef1')))
    assert out and report['prompt_versions'] and not failures([report])


def test_task_started_during_teardown_is_still_recorded(tmp_path):
    token = canary_token('teardown', 'child')

    async def parent(replay):
        async def child():
            try:
                await asyncio.Event().wait()
            finally:
                await replay.world.channels[CONFIGURED].send(f'late {token}')
        asyncio.ensure_future(child())
        await asyncio.sleep(0)

    spawn = Inspect('spawn', lambda replay: asyncio.ensure_future(parent(replay)))
    replay = counted(Scenario('teardown', '', [Say(BO, 'fri hi'), spawn], {'conversation': [reply('hi')]}), tmp_path)
    assert [sink for sink, _ in replay.leaks([token])] == ['discord']


def test_a_polling_task_left_at_teardown_is_deterministic(tmp_path):
    async def poll():
        while True:
            await asyncio.sleep(30)

    scenario = Scenario('poll', '', [Say(BO, 'fri hi'), Inspect('loop', lambda r: asyncio.ensure_future(poll()))],
                        {'conversation': [reply('hi')]})
    first, second = counted(scenario, tmp_path/'a'), counted(scenario, tmp_path/'b')
    assert first.sched.sequence == second.sched.sequence and first.sched.kinds == second.sched.kinds


def test_attachment_description_is_recorded(tmp_path):
    import io

    import discord
    token = canary_token('file', 'description')
    out = json.dumps(discord.File(io.BytesIO(b'invented'), filename='note.txt', description=token), default=plain)
    assert token in out


def test_unknown_payload_from_background_work_fails_the_run(tmp_path):
    async def send(replay):
        try:
            await replay.world.channels[CONFIGURED].send(embed=object())
        except TypeError:
            pass  # Background work that swallows the error.

    scenario = Scenario('bad', '', [Inspect('bad', lambda r: asyncio.ensure_future(send(r)))])
    with pytest.raises(TypeError, match='recorder does not know'):
        counted(scenario, tmp_path)


def test_finally_of_a_child_started_by_cancellation_and_of_an_async_generator_are_recorded(tmp_path):
    token, gen_token = canary_token('cancel', 'tail'), canary_token('cancel', 'gen')
    held = []

    def spawn(replay):
        channel = replay.world.channels[CONFIGURED]

        async def tail():
            try:
                await asyncio.get_running_loop().create_future()
            finally:
                await channel.send(token)

        async def parent():
            try:
                await asyncio.get_running_loop().create_future()
            finally:
                asyncio.ensure_future(tail())

        async def gen():
            try:
                yield 1
                await asyncio.get_running_loop().create_future()
            finally:
                await channel.send(gen_token)

        held.append(gen())
        asyncio.ensure_future(held[0].__anext__())
        return asyncio.ensure_future(parent())

    replay = counted(Scenario('cancel', '', [Inspect('spawn', spawn)]), tmp_path)
    assert {sink for sink, _ in replay.leaks([token, gen_token])} == {'discord'}
    assert len(replay.leaks([token, gen_token])) == 2


def test_numeric_short_sha_does_not_mask_an_id(tmp_path):
    ident = '991234567901234567'
    replay = counted(Scenario('id_probe', '', [Say(BO, 'fri hi', label=ident)], {'conversation': [reply('hi')]}),
                     tmp_path)
    with pytest.raises(TranscriptError, match='ID-sized'):
        lines(replay, '1234567')


def test_scripted_run_reads_no_provider_credential(tmp_path):
    from unittest.mock import patch
    with patch.dict(os.environ, {'JPCALL_OPENAI_API_KEY': 'invented-value', 'OPENAI_API_KEY': 'invented-value'}):
        seen = []
        counted(CLOSING, tmp_path, injector=Injector(('step', 0), lambda r: seen.append(dict(os.environ))))
    assert not any(v == 'invented-value' for v in seen[0].values())
    with pytest.raises(ValueError, match='synthetic subscription'):
        Replay(CLOSING, tmp_path/'b', subscription=object())


def test_every_send_during_cancellation_is_recorded(tmp_path):
    """Cancellation runs in asyncio's order, which isn't fixed: what holds is that every write is recorded, after
    cancel_at, and that the counted log before it is the same in every run."""
    def spawn(replay):
        channel = replay.world.channels[CONFIGURED]

        async def wait_then(text):
            try:
                await asyncio.get_running_loop().create_future()
            finally:
                await channel.send(text)
        for text in ('a', 'b', 'c', 'd'):
            asyncio.ensure_future(wait_then(text))

    scenario = Scenario('order', '', [Inspect('spawn', spawn)])
    runs = [counted(scenario, tmp_path/str(i)) for i in range(3)]
    for replay in runs:
        sent = [(p, json.loads(body)['content']) for p, body in replay.streams['discord']]
        assert sorted(text for _, text in sent) == ['a', 'b', 'c', 'd']
        assert all(p >= replay.sched.cancel_at for p, _ in sent)
        assert not any(s.deliveries for s in replay.steps)  # the transcript ends at cancel_at
    assert runs[0].ordered() == runs[1].ordered() == runs[2].ordered()
    assert runs[0].sched.sequence == runs[1].sched.sequence == runs[2].sched.sequence


def test_crossings_are_exact_sinks_only(tmp_path):
    replay = counted(ASK, tmp_path)
    canary = replay.canaries['ask']
    assert {sink for sink, _ in replay.crossings([canary])} == {'provider', 'controller'}
    assert {'rows'} <= {sink for sink, _ in replay.leaks([canary])} - {sink for sink, _ in replay.crossings([canary])}


def test_no_op_injector_leaves_the_log_before_cancellation_unchanged(tmp_path):
    base = counted(ASK, tmp_path/'base')
    for family, n in (('checkpoint', len(base.sched.kinds)), ('step', len(base.sched.sequence))):
        for k in (0, n//2, n-1):
            replay = counted(ASK, tmp_path/f'{family}{k}', injector=Injector((family, k), lambda r: None))
            log = [entry for entry in replay.sched.log[:replay.sched.cancel_at] if entry[0] != 'injection']
            assert log == base.sched.log[:base.sched.cancel_at], (family, k)


def test_claude_background_request_with_a_plain_system_prompt():
    from replay.claude import as_plan
    assert as_plan({'model': 'm', 'system': 'be brief', 'messages': []})['instructions'] == 'be brief'



def test_two_runs_give_identical_sink_bytes(tmp_path):
    a, b = counted(ASK, tmp_path/'a'), counted(ASK, tmp_path/'b')
    assert a.ordered() == b.ordered() and a.sched.cancel_at


@pytest.mark.parametrize('from_generator', [False, True])
@pytest.mark.parametrize('hops', [1, 3, 7, 40])
def test_a_send_from_a_callback_chain_is_recorded_fails_the_run_or_never_happens(tmp_path, hops, from_generator):
    """Loop callbacks aren't tasks, and teardown doesn't wait for them: a send they start is recorded, or fails the
    run when it lands after capture ended, or never happens because the loop closed first. Never sent unrecorded."""
    token = canary_token('queued', 'send')
    channels = []

    def schedule(replay):
        loop, channel = asyncio.get_running_loop(), replay.world.channels[CONFIGURED]
        channels.append(channel)

        def resume(left):
            loop.call_soon(resume, left - 1) if left else loop.create_task(channel.send(token))
        if not from_generator:
            loop.call_soon(resume, hops)
            return None

        async def opened():
            try:
                yield
            finally:
                loop.call_soon(resume, hops)

        async def start(agen):
            await anext(agen)
        agen = opened()
        asyncio.create_task(start(agen))
        return agen

    try:
        replay = counted(Scenario('queued', '', [Inspect('outbox', schedule)]), tmp_path)
    except RuntimeError as exc:
        assert 'after capture ended' in str(exc)
    else:
        assert replay.crossings([token]) or not channels[0].send.await_count


def test_a_task_outside_the_factory_fails_the_run(tmp_path):
    def spawn(_):
        async def wait():
            await asyncio.Event().wait()
        return asyncio.ensure_future(wait()), asyncio.Task(wait())

    with pytest.raises(RuntimeError, match='without the loop'):
        counted(Scenario('direct', '', [Inspect('spawn', spawn)]), tmp_path)


def test_a_finished_direct_task_that_writes_a_sink_fails_the_run(tmp_path):
    def spawn(replay):
        async def write():
            replay.record('discord', b'synthetic')
        return asyncio.Task(write())

    with pytest.raises(RuntimeError, match='without the loop'):
        counted(Scenario('direct_done', '', [Inspect('spawn', spawn), Wait(5)]), tmp_path)


def test_a_member_cooldown_is_the_same_in_every_run(tmp_path):
    """The controller draws a cooldown length from SystemRandom once a member passes the public turn limit."""
    steps = [Say(BO, f'fri turn {i}', label=f't{i}') for i in range(21)]
    scenario = Scenario('cooldown', '', steps, {'conversation': [reply(f'ok {i}') for i in range(20)]})
    first, second = counted(scenario, tmp_path/'a'), counted(scenario, tmp_path/'b')
    assert any('agent_sessions' in text for _, text in first.sinks()['rows'])
    assert first.ordered() == second.ordered() and lines(first) == lines(second)
    assert first.sinks()['rows'][0][1] == second.sinks()['rows'][0][1]  # The cooldown is written before teardown.


def test_retained_text_after_a_nul_is_searchable(tmp_path):
    token = canary_token('nul', 'note')

    def retain(replay):
        with sqlite3.connect(replay.root/'controller.sqlite3') as db:
            db.execute('CREATE TABLE synthetic_notes (body TEXT, raw BLOB)')
            db.execute('INSERT INTO synthetic_notes VALUES (?, ?)', ('fern\x00' + token, b'\x00' + token.encode()))

    replay = counted(Scenario('nul', '', [Inspect('persist', retain)]), tmp_path)
    assert [sink for sink, _ in replay.leaks([token])] == ['rows']


def test_a_canary_inside_a_base64_image_is_found():
    import base64
    token = canary_token('photo', 'comment')
    image = base64.b64encode(b'\x89PNG...' + token.encode() + b'...').decode()
    plan = json.dumps({'input': [{'content': [{'type': 'input_image', 'image_url': f'data:image/png;base64,{image}'}]}]})
    claude = json.dumps({'messages': [{'content': [{'type': 'image', 'source': {'type': 'base64', 'data': image}}]}]})
    assert find({'provider': [(1, plan.encode()), (2, claude)]}, [token]) == [('provider', 1), ('provider', 2)]


def test_an_over_budget_request_is_not_recorded(tmp_path):
    scenario = Scenario('budget', '', [Say(BO, 'fri one'), Wait(60), Say(BO, 'fri two', label='two', canary=True)],
                        {'conversation': [reply('a'), reply('b')]})
    replay = Replay(scenario, tmp_path, max_calls=1).run()
    assert replay.transport.calls == 1
    assert 'provider' not in {sink for sink, _ in replay.crossings([replay.canaries['two']])}


def test_id_counter_is_scripted_only_and_undone_after_the_run(tmp_path):
    import random as real_random
    import secrets as real_secrets
    import uuid as real_uuid

    import httpx

    from replay.test_replay import live_reply
    real = (real_uuid.uuid4, real_secrets.token_hex, real_secrets.token_bytes, real_secrets.randbits,
            real_random.SystemRandom, sqlite3.connect)
    seen = {}

    def probe(replay):
        draws = (real_uuid.uuid4().hex, real_secrets.token_hex(8), real_secrets.token_bytes(0),
                 real_secrets.randbits(62), real_random.SystemRandom().random())
        seen.setdefault(replay.mode, []).append(draws)
        return draws

    scenario = Scenario('ids', '', [Inspect('probe', probe), Say(BO, 'fri hi')], {'conversation': [reply('hi')]})
    counted(scenario, tmp_path/'a')
    counted(scenario, tmp_path/'b')
    run(scenario, tmp_path/'live', live=httpx.MockTransport(live_reply('hi')), max_calls=1)
    [first, second], [live] = seen['scripted'], seen['live']
    assert first == second and first[2] == b'' and first[3] < 2**62  # Repeatable, and the real types and ranges.
    assert all(x != y for x, y in zip(first, live) if x != b'')  # A live run keeps real randomness.
    assert (real_uuid.uuid4, real_secrets.token_hex, real_secrets.token_bytes, real_secrets.randbits,
            real_random.SystemRandom, sqlite3.connect) == real


def test_two_controller_requests_get_distinct_ids(tmp_path):
    """Gene's job ID is a UUID's first 12 hex digits: scripted IDs must vary there too."""
    def seed(replay):
        first = replay.store.request(str(GUILD), str(BO), 'fri-draft:one', '', 'first draft')
        second = replay.store.request(str(GUILD), str(BO), 'fri-draft:two', '', 'second draft')
        return first['id'], second['id']

    replay = counted(Scenario('two_requests', '', [Inspect('seed', seed)]), tmp_path)
    assert len(set(replay.inspections['seed'])) == 2


def test_sqlite_randomblob_keeps_its_length_and_minimum(tmp_path):
    def sample(replay):
        with sqlite3.connect(replay.root/'controller.sqlite3') as db:
            return db.execute('WITH RECURSIVE n(x) AS (VALUES(1) UNION ALL SELECT x+1 FROM n WHERE x<300) '
                              'SELECT min(length(randomblob(1))), max(length(randomblob(0))) FROM n').fetchone()

    replay = counted(Scenario('randomblob', '', [Inspect('sample', sample)]), tmp_path)
    assert replay.inspections['sample'] == (1, 1)


def test_snapshot_reads_a_table_whose_name_has_a_quote(tmp_path):
    token = canary_token('sqlite', 'quoted')

    def retain(replay):
        with sqlite3.connect(replay.root/'controller.sqlite3') as db:
            db.execute('CREATE TABLE "a""b" (content TEXT)')
            db.execute('INSERT INTO "a""b" VALUES (?)', (token,))

    replay = counted(Scenario('quoted_table', '', [Inspect('retain', retain)]), tmp_path)
    assert ('rows', len(replay.sched.log)) in replay.leaks([token])


def test_watchdog_alert_is_the_same_in_every_run(tmp_path):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from fri.fri_watch import CHECKS

    def schedule(replay):
        watch = replay.fri.watcher
        watch.read = AsyncMock(return_value=('unreachable', {}))
        channel = replay.world.channels[CONFIGURED]
        replay.fri.get_user = lambda _: SimpleNamespace(dm_channel=channel)

        async def outage():
            for _ in range(CHECKS):
                await watch.check()
        return asyncio.create_task(outage())

    scenario = Scenario('watch', '', [Inspect('outage', schedule)])
    first, second = counted(scenario, tmp_path/'a'), counted(scenario, tmp_path/'b')
    assert first.sinks()['discord'] and first.ordered() == second.ordered()


def test_dependent_async_generators_close_and_their_sends_are_recorded(tmp_path):
    token = canary_token('asyncgens', 'send')

    def schedule(replay):
        channel = replay.world.channels[CONFIGURED]
        release = asyncio.Event()

        async def first():
            try:
                yield
            finally:
                await release.wait()  # Waits on the second generator's cleanup.
                await channel.send(token)

        async def second():
            try:
                yield
            finally:
                release.set()

        async def start(a, b):
            await anext(a)
            await anext(b)

        a, b = first(), second()
        asyncio.create_task(start(a, b))
        return a, b

    replay = counted(Scenario('dependent_asyncgens', '', [Inspect('setup', schedule)]), tmp_path,
                     injector=Injector(('checkpoint', 0), lambda _: None))
    assert [sink for sink, _ in replay.crossings([token], after='injection')] == ['discord']


def test_async_generator_cleanup_that_never_ends_fails_the_run(tmp_path):
    def schedule(replay):
        async def stuck():
            try:
                yield
            finally:
                await asyncio.Event().wait()

        async def start(agen):
            await anext(agen)

        agen = stuck()
        asyncio.create_task(start(agen))
        return agen

    with pytest.raises(RuntimeError, match='did not finish within the settle limit'):
        counted(Scenario('stuck_asyncgen', '', [Inspect('setup', schedule)]), tmp_path)


def test_a_sink_write_from_a_scenario_check_fails_the_run(tmp_path):
    from replay.harness import Check

    def check(replay):
        asyncio.run(replay.world.channels[CONFIGURED].send(canary_token('late', 'check')))
        return True

    with pytest.raises(RuntimeError, match='after capture ended'):
        counted(Scenario('late_check', '', [], checks=[Check('send', check)]), tmp_path)


def test_a_finished_direct_task_awaited_by_a_counted_one_fails_the_run(tmp_path):
    def schedule(replay):
        channel = replay.world.channels[CONFIGURED]

        async def direct():
            await channel.send(canary_token('direct', 'send'))

        async def wrapper():
            await asyncio.Task(direct())
        return asyncio.create_task(wrapper())

    with pytest.raises(RuntimeError, match='without the loop'):
        counted(Scenario('finished_direct', '', [Inspect('spawn', schedule)]), tmp_path)


def test_encodings_table_matches_what_reaches_the_sinks(tmp_path):
    """Pins the README rows: escaping keeps a canary, redaction removes a credential-shaped one before the
    provider and controller, and a draft preview page break can split one."""
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from fri.fri_requests import DraftView

    safe, secret = canary_token('redaction', 'ordinary'), canary_token('redaction', 'credential')
    replay = counted(Scenario('redaction', '', [Say(BO, f'fri hello {safe} password={secret}')],
                              {'conversation': [reply('hello')]}), tmp_path/'redact')
    assert any(b'[REDACTED]' in body and safe.encode() in body for _, body in replay.sinks()['provider'])
    assert not replay.crossings([secret]) and replay.crossings([safe])

    token = canary_token('draft_preview', 'boundary')

    def schedule(replay):
        async def show():
            channel = replay.world.channels[CONFIGURED]
            view = DraftView(replay.fri, BO, 'x'*690 + token + 'x'*12, reviewed=True)
            view.interaction_check = AsyncMock(return_value=True)
            first = await channel.send(view.content, view=view)
            await view.next(SimpleNamespace(response=SimpleNamespace(edit_message=first.edit)))
        return asyncio.create_task(show())

    replay = counted(Scenario('draft_preview', '', [Inspect('pages', schedule)]), tmp_path/'pages')
    first, second = (json.loads(data)['content'] for _, data in replay.sinks()['discord'])
    assert token[:10] in first and token[10:] in second and not replay.crossings([token])

    readme = Path(__file__).with_name('README.md').read_text()
    table = readme.split('### Encodings at the exact sinks', 1)[1].split('A tripwire', 1)[0].lower()
    assert all(word in table for word in ('markdown', 'mention', 'redact', 'preview', 'paginat'))


def test_tripwire_provider_receives_a_member_image_unchanged(tmp_path):
    """If Fri ever re-encodes a member's image before the provider, this fails: an image canary then proves nothing."""
    import base64
    import struct
    import zlib
    from types import SimpleNamespace
    from unittest.mock import patch

    import httpx

    from fri import fri_images, fri_meme_media

    def chunk(kind, data):
        return struct.pack('!I', len(data)) + kind + data + struct.pack('!I', zlib.crc32(kind + data))
    png = (b'\x89PNG\r\n\x1a\n' + chunk(b'IHDR', struct.pack('!2I5B', 1, 1, 8, 2, 0, 0, 0))
           + chunk(b'tEXt', b'Comment\x00' + canary_token('photo', 'comment').encode())
           + chunk(b'IDAT', zlib.compress(b'\x00\x40\x80\x40')) + chunk(b'IEND', b''))
    cdn = httpx.MockTransport(lambda _: httpx.Response(200, content=png, headers={'Content-Type': 'image/png'}))

    async def load(url, channel, **kwargs):
        return await fri_meme_media.load_image(url, channel, transport=cdn, **kwargs)

    def seed(replay):
        post = replay.world.message(20, '', CONFIGURED, label='photo')
        post.attachments = [SimpleNamespace(url='https://cdn.discordapp.com/attachments/1/2/fern.png', width=1,
                                            height=1, size=len(png), content_type='image/png',
                                            is_spoiler=lambda: False)]

    scenario = Scenario('photo', '', [Inspect('seed', seed), Say(BO, 'fri what color is this?')],
                        {'conversation': [reply('green')]})
    with patch.object(fri_images, 'load_image', load):
        replay = counted(scenario, tmp_path)
    urls = [part['image_url'] for _, body in replay.sinks()['provider'] for m in json.loads(body)['input']
            if isinstance(m['content'], list) for part in m['content'] if part['type'] == 'input_image']
    assert urls and all(base64.b64decode(u.split(',', 1)[1]) == png for u in urls)
    assert replay.crossings([canary_token('photo', 'comment')])


def test_sqlite_randomblob_coerces_its_argument_like_sqlite(tmp_path):
    args = ('NULL', "'5'", '2.9', "'abc'", "X'03'", '-3', "'2.9x'", '-1e999', "'\u00a05'", "' 5'", "'\t7'")

    def lengths():
        with sqlite3.connect(':memory:') as db:
            return [len(db.execute(f'SELECT randomblob({arg})').fetchone()[0]) for arg in args]

    real = lengths()  # Unpatched SQLite, outside any replay.
    assert real == [1, 5, 2, 1, 1, 1, 2, 1, 1, 5, 7]
    assert counted(Scenario('randomblob_args', '', [Inspect('sample', lambda replay: lengths())]),
                   tmp_path).inspections['sample'] == real


def test_a_generator_started_by_another_ones_cleanup_is_closed_within_the_limit(tmp_path):
    def schedule(replay):
        async def nested():
            try:
                yield
            finally:
                await asyncio.Event().wait()  # Never ends.

        async def outer():
            try:
                yield
            finally:
                inner = nested()
                replay.inspections['inner'] = inner  # Held, so only the teardown's own shutdown closes it.
                await anext(inner)

        agen = outer()
        asyncio.ensure_future(anext(agen))
        return agen

    with pytest.raises(RuntimeError, match='did not finish within the settle limit'):
        counted(Scenario('nested_generator', '', [Inspect('schedule', schedule)]), tmp_path)


def test_fris_mention_removal_can_join_a_split_canary(tmp_path):
    """The encodings row for addressed_content: removal joins the text around Fri's mention."""
    token = canary_token('addressed', 'middle')
    replay = counted(Scenario('addressed', '', [Say(BO, f'fri check {token[:8]}<@{FRI}>{token[8:]}')],
                              {'conversation': [reply('okay')]}), tmp_path)
    assert {'provider', 'controller'} <= {sink for sink, _ in replay.crossings([token])}


def test_cancellation_sends_leave_one_repeatable_transcript(tmp_path):
    """Sol r6-1: sends during cancellation come in asyncio's order, so they stay out of the transcript."""
    def spawn(replay):
        channel = replay.world.channels[CONFIGURED]

        async def wait_then_send(text):
            try:
                await asyncio.Event().wait()
            finally:
                await channel.send(text)

        return [asyncio.create_task(wait_then_send(f'cleanup {i}')) for i in range(12)]

    scenario = Scenario('cancellation_transcript', '', [Inspect('spawn', spawn)])
    runs = [counted(scenario, tmp_path/str(i)) for i in range(4)]
    assert all(r.ordered() == runs[0].ordered() for r in runs)
    assert all(lines(r) == lines(runs[0]) for r in runs)
    assert json.loads(lines(runs[0])[1])['out'] == []
    for r in runs:
        sent = [(p, json.loads(body)['content']) for p, body in r.streams['discord']]
        assert sorted(text for _, text in sent) == sorted(f'cleanup {i}' for i in range(12))
        assert all(p >= r.sched.cancel_at for p, _ in sent)


@pytest.mark.parametrize('opened_before_cancellation', [False, True])
def test_shutdown_closes_a_generator_a_cleanup_task_was_advancing(tmp_path, monkeypatch, opened_before_cancellation):
    """Sol r6-2: tasks spawned by cancelled tasks drain before generator shutdown, so no close meets a running one."""
    monkeypatch.setattr('replay.harness.SETTLE', 0.05)
    token = canary_token('running_generator', 'closed')

    def spawn(replay):
        channel = replay.world.channels[CONFIGURED]

        async def stream():
            try:
                if opened_before_cancellation:
                    yield 'ready'
                try:
                    await asyncio.Event().wait()
                except asyncio.CancelledError:
                    yield 'aborted'
            finally:
                await channel.send(token)

        async def parent():
            agen = stream()
            replay.inspections['stream'] = agen
            if opened_before_cancellation:
                await anext(agen)
            try:
                await asyncio.Event().wait()
            finally:
                asyncio.ensure_future(anext(agen))

        return asyncio.create_task(parent())

    scenario = Scenario('running_generator', '', [Inspect('spawn', spawn)])
    replay = counted(scenario, tmp_path, injector=Injector(('checkpoint', 0), lambda _: None))
    assert replay.inspections['stream'].ag_frame is None
    assert [sink for sink, _ in replay.crossings([token], after='injection')] == ['discord']


def test_sqlite_randomblob_takes_non_finite_and_non_ascii_sizes_like_sqlite(tmp_path):
    """Sol r6-3 and its Unicode note: SQLite gives one byte for these; the scripted function must not crash."""
    def sample(_):
        with sqlite3.connect(':memory:') as db:
            return ([db.execute(f'SELECT length(randomblob({arg}))').fetchone()[0] for arg in ('-1e999', "'nan'")]
                    + [db.execute('SELECT length(randomblob(?))', (v,)).fetchone()[0]
                       for v in ('\u0663', '\xa03', b'\xa03', float('nan'), float('-inf'))])

    expected = sample(None)
    assert expected == [1] * 7
    assert counted(Scenario('randomblob_odd_sizes', '', [Inspect('sample', sample)]), tmp_path).inspections[
        'sample'] == expected


def test_a_mention_only_message_reaches_the_sinks_as_hey(tmp_path):
    """The encodings table's `hey` row, against today's code path."""
    replay = counted(Scenario('mention_only', '', [Say(BO, f'<@{FRI}>')], {'conversation': [reply('hello')]}),
                     tmp_path)
    turns = [entry['json'] for _, body in replay.streams['controller']
             if (entry := json.loads(body))['path'] == '/chat/turn']
    provider = [json.loads(body) for _, body in replay.streams['provider']]
    assert [turn['input'] for turn in turns] == ['hey']
    assert [json.loads(payload['input'][-1]['content'])['message'] for payload in provider] == ['hey']
    readme = (Path(__file__).parent/'README.md').read_text()
    table = readme.split('### Encodings at the exact sinks', 1)[1].split('A tripwire', 1)[0]
    assert any('`hey`' in row and 'mention' in row for row in table.splitlines())


@pytest.mark.parametrize('pin_order', [True, False])
def test_transcript_is_independent_of_cancellation_send_order(tmp_path, monkeypatch, pin_order):
    """Sol r7-1: controller and model calls during cancellation are summarized apart from the steps, so a receipt's
    tokens can't move between transcripts with asyncio's order. Errors there still reach report()."""
    def spawn(replay):
        channel = replay.world.channels[CONFIGURED]

        async def finish(tokens):
            try:
                await asyncio.Event().wait()
            finally:
                try:
                    await channel.send(f'cleanup {tokens}')
                except discord.HTTPException:
                    return
                result = await replay.fri.api('POST', '/chat/usage/report', {
                    'attempt_id': f'{tokens:032x}', 'model': 'synthetic', 'effort': '',
                    'status': 'completed', 'counters': {'input_tokens': tokens},
                })
                assert result['ok']

        return [asyncio.create_task(finish(n), name=f'cleanup {n}') for n in (1, 2)]

    scenario = Scenario('cleanup_usage', '', [Inspect('spawn', spawn), FailNextDelivery()])
    native_all_tasks = asyncio.all_tasks
    runs = []
    for i in range(2 if pin_order else 12):
        replay = Replay(scenario, tmp_path/str(i))

        def ordered_tasks(*args, replay=replay, i=i):
            tasks = native_all_tasks(*args)
            return tasks if replay.sched.cancel_at is None else sorted(tasks, key=asyncio.Task.get_name,
                                                                         reverse=bool(i))

        with monkeypatch.context() as patched:
            if pin_order:
                patched.setattr(asyncio, 'all_tasks', ordered_tasks)
            replay.run()
        runs.append(replay)

    assert all(r.ordered() == runs[0].ordered() for r in runs)
    for replay in runs:
        assert sorted(json.loads(body)['content'] for _, body in replay.streams['discord']) == ['cleanup 1', 'cleanup 2']
        usage = [pos for pos, body in replay.streams['controller'] if json.loads(body)['path'] == '/chat/usage/report']
        assert len(usage) == 1 and usage[0] >= replay.sched.cancel_at
        assert [c.status for c in replay.cancellation.controller] == [200]
    assert all(lines(r) == lines(runs[0]) for r in runs)


async def post_usage(replay, attempt, counters):
    reply = await replay.fri.api('POST', '/chat/usage/report', {
        'attempt_id': f'{attempt:032x}', 'model': 'synthetic', 'effort': '',
        'status': 'completed', 'counters': counters,
    })
    assert reply['ok']


def two_cancellation_orders(scenario, tmp_path, monkeypatch):
    native_all_tasks = asyncio.all_tasks
    for reverse in (False, True):
        replay = Replay(scenario, tmp_path/str(reverse))

        def all_tasks(*args, replay=replay, reverse=reverse, **kwargs):
            tasks = native_all_tasks(*args, **kwargs)
            return tasks if replay.sched.cancel_at is None else sorted(tasks, key=asyncio.Task.get_name,
                                                                         reverse=reverse)

        with monkeypatch.context() as patched:
            patched.setattr(asyncio, 'all_tasks', all_tasks)
            yield replay.run()


def test_a_receipt_keeps_its_counters_when_the_caller_reuses_them(tmp_path, monkeypatch):
    """Sol r8-1: a receipt summarized before cancel_at keeps its own counters, whatever cleanup does later."""
    monkeypatch.setattr('replay.harness.SETTLE', 0.08)

    def spawn(replay):
        counters = {'input_tokens': 10}

        async def earlier():
            await post_usage(replay, 1, counters)
            for count in (2, 3):
                asyncio.create_task(flush(count), name=f'flush-{count}')

        async def flush(count):
            try:
                await asyncio.Event().wait()
            finally:
                counters['input_tokens'] = count
                await post_usage(replay, count, counters)

        return asyncio.create_task(earlier())

    first, second = two_cancellation_orders(Scenario('reuse_counters', '', [Inspect('spawn', spawn)]),
                                            tmp_path, monkeypatch)
    for replay, want in ((first, [10, 2, 3]), (second, [10, 3, 2])):
        posted = [(pos, record['json']['counters']['input_tokens']) for pos, body in replay.streams['controller']
                  if (record := json.loads(body))['path'] == '/chat/usage/report']
        assert [count for _, count in posted] == want
        assert posted[0][0] < replay.sched.cancel_at <= posted[1][0]
    assert first.ordered() == second.ordered()
    a, b = (json.loads(lines(replay)[-1]) for replay in (first, second))
    a.pop('checks'), b.pop('checks')
    assert a == b


def test_report_totals_count_cancellation_work(tmp_path):
    """Sol r8-2: report() totals include the cancellation step, as its error scan does."""
    def spawn(replay):
        async def flush():
            try:
                await asyncio.Event().wait()
            finally:
                await replay.transport.handle_async_request(httpx.Request(
                    'POST', 'http://provider.replay/responses',
                    json={'model': 'synthetic', 'input': [], 'instructions': 'synthetic flush'}))
                await post_usage(replay, 1, {'input_tokens': 17})

        return asyncio.create_task(flush())

    replay = counted(Scenario('teardown_usage', '', [Inspect('spawn', spawn)], {'internal': [{}]}), tmp_path)
    [(position, _)] = replay.streams['provider']
    assert position >= replay.sched.cancel_at
    report = replay.report()
    assert report['model_calls'] == 1 and not report['unused_script']
    assert report['tokens']['input_tokens'] == 17 and report['prompt_versions']


def test_an_unscripted_cleanup_call_names_the_cancellation_step(tmp_path, monkeypatch):
    """Sol r8 NIT: the refusal names the step the call is summarized under."""
    monkeypatch.setattr('replay.harness.SETTLE', 0.08)

    def spawn(replay):
        async def work():
            try:
                await asyncio.Event().wait()
            finally:
                await replay.transport.handle_async_request(httpx.Request(
                    'POST', 'http://provider.replay/responses', json={'model': 'synthetic'}))
        return asyncio.create_task(work())

    with pytest.raises(UnscriptedCall, match="in step 'cancellation'"):
        counted(Scenario('cleanup_refusal', '', [Inspect('spawn', spawn)]), tmp_path)


@pytest.mark.parametrize('fail', [False, True])
def test_guarded_discord_transport_is_scoped_even_on_error(tmp_path, monkeypatch, fail):
    from fri import discord_out
    from fri.kernel import discord_transport, sinks

    old_client, old_kernel_client, old_send = object(), object(), object()
    monkeypatch.setattr(discord_out, '_client', old_client)
    monkeypatch.setattr(discord_transport, '_client', old_kernel_client)
    monkeypatch.setitem(sinks._transport, 'send', old_send)
    monkeypatch.setitem(discord_transport._dm_members, 123, 'original')

    def inspect_transport(replay):
        assert discord_out._client is replay.fri
        assert discord_transport._client is replay.fri
        assert callable(sinks._transport['send']) and sinks._transport['send'] is not old_send
        assert 123 not in discord_transport._dm_members
        discord_transport._dm_members[456] = 'synthetic'
        if fail:
            raise ValueError('synthetic failure')

    scenario = Scenario('transport_scope', '', [Inspect('transport', inspect_transport)])
    if fail:
        with pytest.raises(ValueError, match='synthetic failure'):
            Replay(scenario, tmp_path).run()
    else:
        Replay(scenario, tmp_path).run()
    assert discord_out._client is old_client
    assert discord_transport._client is old_kernel_client
    assert sinks._transport['send'] is old_send
    assert discord_transport._dm_members[123] == 'original'
    assert 456 not in discord_transport._dm_members
