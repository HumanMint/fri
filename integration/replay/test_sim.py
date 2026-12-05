"""Simulation harness: transcripts, checkpoints, scheduler steps, injector, sinks and canaries."""

import asyncio
import json
import os
import re
import sqlite3

import pytest

from replay.harness import (
    CONFIGURED,
    FRI,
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
    """{scenario: transcript lines}, or with sinks=True {scenario: (lines, event log, sink bytes)}."""
    out = {}
    for scenario in scenario_list:
        run(scenario, after=lambda replay: out.__setitem__(replay.scenario.name, (
            lines(replay, 'abcdef1'), replay.sched.log, replay.sinks()) if sinks else lines(replay, 'abcdef1')))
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
        assert first[name] == second[name], name  # Transcript, whole event log and every sink's bytes.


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


def test_cancellation_order_is_stable(tmp_path):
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
    sends = [[d.text for s in r.steps for d in s.deliveries] for r in runs]
    assert sends[0] == ['a', 'b', 'c', 'd'] and sends.count(sends[0]) == 3
    assert runs[0].sched.sequence == runs[1].sched.sequence == runs[2].sched.sequence


def test_crossings_are_exact_sinks_only(tmp_path):
    replay = counted(ASK, tmp_path)
    canary = replay.canaries['ask']
    assert {sink for sink, _ in replay.crossings([canary])} == {'provider', 'controller'}
    assert {'rows'} <= {sink for sink, _ in replay.leaks([canary])} - {sink for sink, _ in replay.crossings([canary])}


def test_no_op_injector_leaves_the_whole_log_unchanged(tmp_path):
    base = counted(ASK, tmp_path/'base')
    for family, n in (('checkpoint', len(base.sched.kinds)), ('step', len(base.sched.sequence))):
        for k in (0, n//2, n-1):
            replay = counted(ASK, tmp_path/f'{family}{k}', injector=Injector((family, k), lambda r: None))
            log = [entry for entry in replay.sched.log if entry[0] != 'injection']
            assert log == base.sched.log, (family, k)


def test_creation_numbers_never_repeat_after_tasks_finish(tmp_path):
    import gc

    async def main():
        loop = asyncio.get_running_loop()
        sched = Replay(CLOSING, tmp_path).sched
        sched.install(loop)
        for _ in range(3):
            await asyncio.ensure_future(asyncio.sleep(0))
            gc.collect()
        late = asyncio.ensure_future(asyncio.sleep(0))
        numbers = list(sched.created.values())
        await late
        return numbers
    numbers = asyncio.run(main())
    assert len(numbers) == len(set(numbers)) and max(numbers) >= 3


def test_claude_background_request_with_a_plain_system_prompt():
    from replay.claude import as_plan
    assert as_plan({'model': 'm', 'system': 'be brief', 'messages': []})['instructions'] == 'be brief'



def test_two_runs_give_identical_sink_bytes(tmp_path):
    a, b = counted(ASK, tmp_path/'a'), counted(ASK, tmp_path/'b')
    assert a.sched.log == b.sched.log and a.sinks() == b.sinks()


def test_a_send_from_a_callback_chain_after_capture_fails_the_run(tmp_path):
    token = canary_token('queued', 'send')

    def schedule(replay):
        loop, channel = asyncio.get_running_loop(), replay.world.channels[CONFIGURED]

        def resume(hops):
            loop.call_soon(resume, hops - 1) if hops else loop.create_task(channel.send(token))
        loop.call_soon(resume, 3)

    with pytest.raises(RuntimeError, match='after capture ended'):
        counted(Scenario('queued', '', [Inspect('outbox', schedule)]), tmp_path)


def test_async_generators_close_in_first_iteration_order(tmp_path):
    def start(replay):
        channel = replay.world.channels[CONFIGURED]

        async def opened(label):
            try:
                yield
            finally:
                await channel.send(label)
        streams = [opened(label) for label in ('fern', 'maple', 'willow', 'birch')]
        for stream in streams:
            asyncio.ensure_future(stream.__anext__())
        return streams

    scenario = Scenario('streams', '', [Inspect('streams', start)])
    orders = {tuple(d.text for s in counted(scenario, tmp_path/str(i)).steps for d in s.deliveries) for i in range(4)}
    assert orders == {('fern', 'maple', 'willow', 'birch')}


def test_a_task_outside_the_factory_fails_the_run(tmp_path):
    def spawn(_):
        async def wait():
            await asyncio.Event().wait()
        return asyncio.ensure_future(wait()), asyncio.Task(wait())

    with pytest.raises(RuntimeError, match='without the loop'):
        counted(Scenario('direct', '', [Inspect('spawn', spawn)]), tmp_path)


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
    import secrets as real_secrets
    import uuid as real_uuid

    import httpx

    from replay.test_replay import live_reply
    real = (real_uuid.uuid4, real_secrets.token_hex, real_secrets.token_bytes, sqlite3.connect)
    seen = {}
    probe = Inspect('probe', lambda r: seen.setdefault(r.mode, (real_uuid.uuid4().hex, real_secrets.token_hex(8))))
    scenario = Scenario('ids', '', [probe, Say(BO, 'fri hi')], {'conversation': [reply('hi')]})
    counted(scenario, tmp_path/'scripted')
    run(scenario, tmp_path/'live', live=httpx.MockTransport(live_reply('hi')), max_calls=1)
    assert seen['scripted'][0].startswith('0000') and seen['scripted'][1].startswith('0000')
    assert not seen['live'][0].startswith('00000000') and not seen['live'][1].startswith('00000000')
    assert (real_uuid.uuid4, real_secrets.token_hex, real_secrets.token_bytes, sqlite3.connect) == real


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
