"""A member putting right the song Gene just played for them ("not that one, X") gets X queued, once."""
import asyncio
import datetime as dt
from types import SimpleNamespace

import discord
from compat_tests.red import red, runtime
from compat_tests.shared_helpers import control_body

from fri.state.control_store import Controls

FIX = 'not the one, i meant join us for a bite'


def played(store, **changes):
    """The member's earlier play, finished by Gene a minute ago."""
    controls = Controls(store)
    first = control_body(**{'source': {**control_body()['source'], 'id': str(discord.utils.time_snowflake(
        dt.datetime.now(dt.timezone.utc)-dt.timedelta(seconds=60)))}, **changes})
    controls.enqueue(first)
    claim = controls.poll(['play'])
    controls.finish(claim['id'], claim['lease'], {'output': 'Track Enqueued'})
    with store.connection() as db:
        db.execute('UPDATE gene_controls SET created=created-60')
    return claim['id']


@red
def test_gene_runs_a_correction_with_or_without_the_controllers_find_and_still_refetches_the_message():
    async def scenario():
        for extra in ({}, {'correction_of': 'earlier'}):
            bot, runner, cog, claim, member, channel, calls, message = await runtime()
            member.voice = SimpleNamespace(channel=SimpleNamespace(id=8))
            message.content = FIX
            try:
                plain = {**claim, 'request_text': FIX, 'argument': 'join us for a bite', **extra}
                result = await runner.execute(cog, plain)
                assert 'Track Enqueued' in result['output'] and len(calls) == 1
            finally:
                await bot.close()
            # Fresh runtime: play's per-user cooldown must not mask the message refetch.
            bot, runner, cog, claim, member, channel, calls, message = await runtime()
            member.voice = SimpleNamespace(channel=SimpleNamespace(id=8))
            message.content = 'never mind'  # Edited after the request: Red's fences still refuse it.
            try:
                blocked = await runner.execute(cog, {**claim, 'request_text': FIX, 'argument': 'join us for a bite', **extra})
                assert 'edited' in blocked['blocked'] and not calls
                cog.api.assert_not_awaited()
            finally:
                await bot.close()
    asyncio.run(scenario())


def correction_claim(store, text, argument):
    """What Gene's poll hands out for a play request typed as `text`, with its own fresh Discord message id."""
    controls = Controls(store)
    with store.connection() as db:
        db.execute('UPDATE gene_controls SET created=created-5')
    controls.enqueue(control_body(**{'request_text': text, 'argument': argument, 'source': {**control_body()['source'],
        'id': str(discord.utils.time_snowflake(dt.datetime.now(dt.timezone.utc)))}}))
    return controls.poll(['play'])


@red
def test_a_queued_correction_reaches_pinned_gene_marked_once(store):
    fix, argument = 'not that one, i meant join us for a bite', 'join us for a bite'

    async def scenario():
        bot, runner, cog, claim, member, channel, calls, message = await runtime()
        member.voice = SimpleNamespace(channel=SimpleNamespace(id=8))
        try:
            prior = played(store)
            claim = correction_claim(store, fix, argument)
            assert claim['correction_of'] == prior
            message.id, message.content = int(claim['source']['id']), fix
            result = await runner.execute(cog, claim)
            assert 'Track Enqueued' in result['output'] and len(calls) == 1
            again = correction_claim(store, fix, argument)  # The same prior play is put right once.
            assert 'correction_of' not in again
            message.id = int(again['source']['id'])
            assert 'blocked' in await runner.execute(cog, again) and len(calls) == 1
        finally:
            await bot.close()
    asyncio.run(scenario())


def test_the_controller_alone_decides_a_correction_marker(store):
    prior = played(store)
    controls = Controls(store)
    forged = control_body(correction_of=prior)  # A client-supplied marker is dropped; no prior play, no marker.
    with store.connection() as db:
        db.execute('DELETE FROM gene_controls')
    controls.enqueue(forged)
    assert 'correction_of' not in controls.poll(['play'])


def test_fri_hears_whether_a_correction_would_find_a_play_even_past_three_reads(store, monkeypatch):
    controls = Controls(store)
    assert not controls.correctable('20', '123', 'public:1')
    played(store)
    for action, text in (('queue', 'fri show the queue'), ('now_playing', "fri what's playing"), ('status', 'fri gene status')):
        with store.connection() as db:
            db.execute('UPDATE gene_controls SET created=created-5')
        controls.enqueue(control_body(**{'action': action, 'argument': '', 'request_text': text,
            'source': {**control_body()['source'], 'id': str(discord.utils.time_snowflake(
                dt.datetime.now(dt.timezone.utc)-dt.timedelta(seconds=30-len(action))))}}))
        claim = controls.poll([action])
        controls.finish(claim['id'], claim['lease'], {'output': 'ok'})
    assert [r['action'] for r in controls.recent('20', '123', 'public:1')] == ['status', 'now_playing', 'queue']
    assert controls.correctable('20', '123', 'public:1')
    assert not controls.correctable('20', '123', 'public:2')


def test_only_a_messages_first_command_can_put_the_last_song_right(store):
    prior, controls = played(store), Controls(store)
    body = control_body(turn='a'*32, request_text='fri play Dreams and then Gypsy')
    controls.enqueue({**body, 'action': 'skip', 'argument': ''})
    controls.enqueue({**body, 'argument': 'Dreams'})
    assert [controls.poll(['play', 'skip']).get('correction_of') for _ in range(2)] == [None, None]
    with store.connection() as db:
        db.execute('UPDATE gene_controls SET created=created-5')
    controls.enqueue({**control_body(turn='b'*32), 'argument': 'Gypsy'})
    assert controls.poll(['play'])['correction_of'] == prior
