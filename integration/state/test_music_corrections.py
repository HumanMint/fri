"""A member putting right the song Gene just played for them ("not that one, X") gets X queued, once."""
import asyncio
import datetime as dt
import time
from types import SimpleNamespace

import discord
import pytest
from compat_tests.red import red, runtime

from fri.state.control_store import Controls
from fri.state.gene_controls import correction
from state.test_gene_controls import control_body

FIX = 'not the one, i meant join us for a bite'


@pytest.mark.parametrize('text,argument,expected', [
    ('wrong song, To The Moon, not To Be With You', 'To Be With You', False),
    ('wrong song, To The Moon, not To Be With You', 'To The Moon', True),
    ('i meant to skip To The Moon', 'To The Moon', False),
    ('wrong song, Love Story, actually no', 'Love Story', False),
    ('actually no, wrong song, Love Story', 'Love Story', True),
    ('not that one, Love Story by Taylor Swift', 'Love Story Taylor Swift', True),
    ('not that one, Love Story by Taylor Swift', 'Taylor Swift', False),
    ('wrong song, "Actually No" by someone', 'Actually No', True),
    (FIX, 'join us for a bite', True),
    ('wrong song, "join us for a bite"', 'join us for a bite', True),
    ('i meant join us for a bite', 'join us for a bite', True),
    ('<@99> not that one, I Will Always Love You', 'I Will Always Love You', True),
    ('join us for a bite', 'join us for a bite', False),
    (FIX, 'someone else song', False),
    (FIX, '', False),
    ('for example: not that one, i meant join us for a bite', 'join us for a bite', False),
])
def test_correction_needs_the_words_and_the_song_in_their_own_message(text, argument, expected):
    assert correction(text, argument) is expected


def test_a_long_message_is_read_without_backtracking():
    text = 'wrong song, love story' + ', no lol' * 300 + ' x'
    started = time.monotonic()
    correction(text, 'love story')
    assert time.monotonic() - started < 1.0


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


def fix(**changes):
    return control_body(**{'request_text': FIX, 'argument': 'join us for a bite', **changes})


def test_a_correction_after_their_own_play_is_queued_once(store):
    prior = played(store)
    controls = Controls(store)
    controls.enqueue(fix())
    claim = controls.poll(['play'])
    assert claim['argument'] == 'join us for a bite' and claim['correction_of'] == prior
    with store.connection() as db:
        db.execute('UPDATE gene_controls SET created=created-10')
    with pytest.raises(ValueError):
        controls.enqueue(fix(source={**control_body()['source'], 'id': str(int(claim['source']['id'])+(1 << 22))}))


@pytest.mark.parametrize('change', ['member', 'conversation', 'old', 'unfinished', 'not play', 'words', 'none'])
def test_a_correction_needs_their_own_recent_finished_play_here(store, change):
    if change == 'member':
        played(store, user_id='21', source={**control_body()['source'], 'user_id': '21',
               'id': str(discord.utils.time_snowflake(dt.datetime.now(dt.timezone.utc)-dt.timedelta(seconds=60)))})
    elif change == 'conversation':
        played(store, conversation_id='public:2', channel_id='2', target_channel_id='2',
               source={**control_body()['source'], 'channel_id': '2',
                       'id': str(discord.utils.time_snowflake(dt.datetime.now(dt.timezone.utc)-dt.timedelta(seconds=60)))})
    elif change == 'not play':
        played(store, action='skip', argument='', request_text='fri skip the song')
    elif change != 'none':
        played(store)
    with store.connection() as db:
        if change == 'old':
            db.execute('UPDATE gene_controls SET created=created-600')
        elif change == 'unfinished':
            db.execute("UPDATE gene_controls SET state='claimed'")
    body = fix(argument='someone else song') if change == 'words' else fix()
    with pytest.raises(ValueError):
        Controls(store).enqueue(body)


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
