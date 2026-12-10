"""A member putting right the song Gene just played for them ("not that one, X") gets X queued, once."""
import asyncio
import datetime as dt
from types import SimpleNamespace

import discord
from compat_tests.red import red, runtime

from fri.state.control_store import Controls
from state.test_gene_controls import control_body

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
def test_gene_runs_a_correction_the_controller_found_and_nothing_else_without_a_request():
    async def scenario():
        bot, runner, cog, claim, member, channel, calls, message = await runtime()
        member.voice = SimpleNamespace(channel=SimpleNamespace(id=8))
        message.content = FIX
        try:
            plain = {**claim, 'request_text': FIX, 'argument': 'join us for a bite'}
            assert 'blocked' in await runner.execute(cog, plain)
            assert not calls
            result = await runner.execute(cog, {**plain, 'correction_of': 'earlier'})
            assert 'Track Enqueued' in result['output'] and len(calls) == 1
        finally:
            await bot.close()
    asyncio.run(scenario())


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
