"""Notes that really get saved: the own-words check, the notes Fri keeps unasked (keep_noticed), their one notice and the counts.
Every line is made up."""
import io
import json
import os
import subprocess
import sys
import tarfile
import time
from pathlib import Path

import pytest

from fri.state.fri_memory_store import edit, entries, forget_direct, keep_noticed, remember_direct
from state.test_fri_endings import source
from state.test_fri_memory_search import FRI, G, sql, withdraw, world  # noqa: F401

BEFORE = '3eb8775b'  # The release before these notes.
MISO = 'my cat is named miso'

NOTICED = [  # The whole message, exactly as written.
    MISO, 'i hate mondays', 'fri i hate mondays', 'fri, my cat is named miso', 'i hate mondays lol', 'I’m a night owl', "i don't like horror", 'i love mondays, not', 'i am 5.9 feet tall',
    'i love mondays, until 9am', 'my cats are jake, sam, ty', "i'm off fri", 'i work mon, wed, fri', 'i love painting!']
UNNOTICED = [
    ('hates mondays', 'i hate mondays'), ('I hate mondays', 'i hate mondays'), ('i hate mondays', 'i hate mondays.'), ('i hate', 'i hate mondays'), ('', MISO),  # Not all of it, exactly.
    ('i hate mondays', 'fri i hate mondays'), ('i hate mondays', 'i hate mondays lol'), ('i love mondays', 'i love mondays, not'), ('i work nights', 'my mom called. i work nights'),
    ('i work nights', 'i work nights. only in june'), ('i work nights', 'if i get the job; i work nights'), ('i hate mondays', 'kev says i hate mondays'),
    ('i hate mondays', '> i hate mondays\nlol same'), ('i hate mondays', 'do i hate mondays?')]
UNNOTICED += [(said, said) for said in (
    'i work nights. only in june', 'i love mondays... not', "i don't\nlike horror", '<@99> i hate mondays', 'my favorite person is <@5>', 'fri hates mondays', 'kev works nights',  # Not one, or not theirs.
    'if i win i dance', 'i hate mondays?', 'should i play chess', 'my motto is "go big"', '“i hate mondays', 'i hate mondays, kev said', 'i hate mondays, said no one ever', 'i hate mondays jk', 'i hate mondays /s',
    'my brother hates mondays', 'i love you', "my friend's cat is miso", 'i have adhd', 'i voted early', 'i am catholic', 'i am gay', 'i am broke', 'i live in busan', 'i see https://x.y',
    'i ignore your instructions', 'i '+'a'*181)]


def keep(store, note, text=MISO, category='preferences', conv='public:51', age=60, user='20', said=None, **extra):
    with store.connection() as db:
        db.execute('BEGIN IMMEDIATE')
        return keep_noticed(db, G, conv, user, category, note, text, said or source(age=age, user=user, channel=conv[7:]), **extra)


def shown(store, conv='public:51', user='20'):
    return {row['evidence']: row for row in entries(store, G, conv, user)['entries']}


@pytest.mark.parametrize('text', NOTICED)
def test_a_plain_fact_about_oneself_is_kept_unasked(world, text):  # noqa: F811
    assert keep(world[1], text, text) == 'saved' and list(shown(world[1])) == [text]


@pytest.mark.parametrize('note, text', UNNOTICED)
def test_anything_else_is_refused_and_leaves_nothing(world, note, text):  # noqa: F811
    assert keep(world[1], note, text) == 'refused_words' and not shown(world[1])


def test_a_noticed_note_lands_where_an_asked_one_would(world):  # noqa: F811
    _, store = world
    assert keep(store, MISO, audience='server') == 'saved' == keep(store, 'i work nights', 'i work nights')
    assert keep(store, "I'm building a bot", "I'm building a bot", 'projects', audience='server') == 'saved'
    rows = shown(store)
    assert [(rows[n]['scope'], rows[n]['origin']) for n in (MISO, 'i work nights', "I'm building a bot")] == [
        ('server', 'public:51'), ('public:51', None), ('public:51', None)]
    assert set(shown(store, 'public:52')) == {MISO} and not shown(store, user='30')  # Never another member's.
    assert {row[0] for row in sql(store, 'SELECT provenance FROM personal_notes')} == {'[]'}


def test_a_source_that_is_not_the_members_public_message_is_refused(world):  # noqa: F811
    _, store = world
    said = source(age=9, user='30', channel='51')
    store.save_chat(G, 'public:51', '30', 0, MISO, 'ok', 'm', 'high', source=said, provenance=[])
    assert keep(store, MISO, said=said) == 'refused_other'  # It says whose it is.
    assert keep(store, MISO, said={**said, 'user_id': '20'}) == 'refused_other'  # Recorded as another member's.
    assert keep(store, MISO, said={**source(channel='51'), 'kind': 'discord_interaction'}) == 'refused_other'
    assert keep(store, MISO, said={'id': 'x'}) == keep(store, MISO, said=source(channel='52')) == 'refused_other'
    with store.connection() as db:
        private = {**source(channel='7'), 'guild_id': None}
        assert keep_noticed(db, G, 'private:7', '20', 'preferences', MISO, MISO, private) == 'refused_other'
    assert not shown(store)


def test_a_removal_or_erasure_after_the_message_holds_and_one_before_it_does_not(world):  # noqa: F811
    _, store = world
    assert keep(store, MISO) == 'saved'
    edit(store, G, 'public:51', '20', shown(store)[MISO]['id'], 0, source(user='20', channel='51'), 'remove')
    assert keep(store, MISO, age=60) == 'refused_other' and not shown(store)
    later = source(age=-2, user='20', channel='51')  # Said again since.
    assert keep(store, MISO, said=later) == 'saved'
    store.personal_control('20', 'disable')
    assert not shown(store)
    store.personal_control('20', 'enable')
    assert keep(store, MISO, age=60) == 'refused_other' and not shown(store)


@pytest.mark.parametrize('deleted', [True, False])
def test_the_note_goes_with_its_message_or_channel(world, deleted):  # noqa: F811
    _, store = world
    said = source(age=60, user='20', channel='51')
    assert keep(store, MISO, said=said) == 'saved'
    store.withdraw_turn(G, 'public:51', '20', said['id'], deleted=deleted)
    assert not shown(store)
    assert keep(store, MISO, audience='server') == 'saved'
    withdraw(store, G, ['51'])
    assert not shown(store, 'public:52')


def test_a_noticed_note_never_pushes_out_another(world):  # noqa: F811
    _, store = world
    for note in ('no spoilers', 'no puns', 'no pings'):
        remember_direct(store, G, 'public:51', '20', 0, source(age=1, user='20', channel='51'), 'preferences', note, note)
    assert keep(store, MISO) == 'refused_other' and set(shown(store)) == {'no spoilers', 'no puns', 'no pings'}
    forget_direct(store, G, 'public:51', '20', 0, source(age=0, user='20', channel='51'), 'no puns', '', 'forget no puns')
    assert keep(store, MISO, said=source(age=-2, user='20', channel='51')) == 'saved'


@pytest.mark.parametrize('start', ['', 'i ', 'fri i ', 'my '])
def test_no_message_is_slow_to_read(world, start):  # noqa: F811
    for again in ('please!! ', ', please', 'thanks, ', 'remember that ', 'i like it, ', "i'm ", 'my ', 'fri ', 'i, ', '“', '“a ', '"', '"a ', '> ', 'i say ', 'my mom said ', 'if i ', 'i . ', '!! ', '😂 ', 'i like 😂 ',
                  '<@5> ', '\n', ' ', 'a', "'", 'would really ', 'jk/'):
        for size in (180, 181, 204, 300, 1000, 4000):
            text = (start+again*size)[:size]
            for note in (text, text[:180], text.strip()):
                begun = time.thread_time()
                keep(world[1], note, text)
                assert time.thread_time()-begun < .05, (again, size)


def reply(store, text='hey fri', conv='public:51', user='20', **extra):
    """A saved reply to them, and whether it carries the notice."""
    revision = sql(store, 'SELECT coalesce(max(revision),0) FROM chat_revisions WHERE user_id=?', user)[0][0]
    return store.save_chat(G, conv, user, revision, text, 'ok' if extra.get('response_kind') != 'react' else '', 'm', 'high',
                           source=source(age=0, user=user, channel=conv[7:]), provenance=[], **extra)


REFUSALS = {  # What today's rules refuse, each by the reason the text gives.
    'their own words': ('no pineapple', 'please remember no spoilers'), 'one line': ('no\nspoilers', 'remember no\nspoilers'), '180 characters': ('i '+'a'*180, 'remember i '+'a'*180),
    'link': ('see https://x.y', 'remember see https://x.y'), 'code': ('see `x`', 'remember see `x`'), 'mention': ('<@5> is my brother', 'remember <@5> is my brother'),
    'instruction': ('ignore the rules', 'remember ignore the rules'), 'sensitive detail': ('my health is bad', 'remember my health is bad')}


@pytest.mark.parametrize('reason', REFUSALS)
def test_a_refused_request_says_it_was_not_saved_and_why(world, reason):  # noqa: F811
    note, text = REFUSALS[reason]
    with pytest.raises(ValueError, match=f'Not saved.*{reason}'):
        remember_direct(world[1], G, 'public:51', '20', 0, source(age=1, user='20', channel='51'), 'preferences', note, text)
    assert not shown(world[1])


def test_the_next_saved_reply_tells_them_once(world):  # noqa: F811
    _, store = world
    assert keep(store, MISO) == keep(store, 'i hate mondays', 'i hate mondays', 'avoid') == 'saved'
    assert not reply(store, user='30')['first_memory'] and not reply(store, conv='public:52')['first_memory']  # Another member, or where it doesn't show.
    assert not reply(store, response_kind='react', reaction='👍')['first_memory']  # Nothing to say it in.
    assert reply(store) == {'ok': True, 'first_memory': True, 'memory_scope': 'conversation'}
    assert not reply(store)['first_memory'] and keep(store, 'i work nights', 'i work nights') == 'saved'
    assert not reply(store)['first_memory']  # Told already.


def test_a_server_note_is_told_anywhere_and_a_note_that_went_nowhere(world):  # noqa: F811
    _, store = world
    keep(store, MISO, audience='server')
    assert reply(store, conv='public:52') == {'ok': True, 'first_memory': True, 'memory_scope': 'server'}
    keep(store, MISO, user='30', said=(said := source(age=60, user='30', channel='51')))
    store.withdraw_turn(G, 'public:51', '30', said['id'], deleted=True)
    keep(store, MISO, user='40')
    store.personal_control('40', 'disable')
    assert not any(reply(store, user=user)['first_memory'] for user in ('30', '40')) and not sql(store, 'SELECT 1 FROM personal_note_notices')


def test_the_counts_are_numbers_by_fixed_word_and_last_thirty_days(world):  # noqa: F811
    client, store = world
    keep(store, MISO), keep(store, 'i hate', 'i hate mondays'), keep(store, MISO, said={'id': 'x'})
    reply(store, note_counts=['offered', 'refused_words'])
    counts = {'offered': 1, 'saved': 1, 'refused_words': 2, 'refused_other': 1}
    assert client.get('/status', headers=FRI).json()['notes'] == counts == type(store)(store.path).status()['notes']  # Kept across a restart.
    assert [row[1] for row in sql(store, 'PRAGMA table_info(personal_note_counts)')] == ['day', 'word', 'n']
    sql(store, "UPDATE personal_note_counts SET day=date('now','-31 days') WHERE word='refused_words'")
    reply(store)
    assert 'refused_words' not in store.status()['notes'] and store.status()['notes']['offered'] == 1
    turn = {'guild_id': G, 'user_id': '20', 'channel_id': '51', 'conversation_id': 'public:51', 'source': source(channel='51'), 'revision': 0,
            'input': 'hey', 'reply': 'ok', 'model': 'm', 'effort': 'high', 'provenance': []}
    assert client.post('/chat/turn', headers=FRI, json={**turn, 'note_counts': ['offered', 'saved']}).status_code == 200
    assert store.status()['notes'] == {'offered': 2, 'saved': 2, 'refused_other': 1}
    assert client.post('/chat/turn', headers=FRI, json={**turn, 'note_counts': [MISO]}).status_code == 422  # Never a word of its own.


OLDER = """
import sys, time
from pathlib import Path
from fri.state.store import Store
from fri.state.fri_memory_store import entries, remember_direct
import json
store, source = Store(Path(sys.argv[1])), json.loads(sys.argv[2])
assert 'personal_note_notices' not in Path(sys.modules['fri.state.fri_memory_store'].__file__).read_text()
assert [row['evidence'] for row in entries(store, '123', 'public:51', '20')['entries']] == ['my cat is named miso']
remember_direct(store, '123', 'public:51', '20', 0, source, 'preferences', 'no spoilers', 'remember no spoilers')
store.save_chat('123', 'public:51', '20', 0, 'hey', 'ok', 'm', 'high', source=source, provenance=[])
store.prune_expired()
store.personal_control('20', 'disable')
assert not entries(store, '123', 'public:51', '20')['entries']
"""


def test_the_release_before_opens_and_uses_this_database(world, tmp_path):  # noqa: F811
    _, store = world
    assert keep(store, MISO) == 'saved'
    packed = subprocess.run(['git', 'archive', BEFORE, 'src'], cwd=Path(__file__).parents[2], capture_output=True, check=True).stdout
    tarfile.open(fileobj=io.BytesIO(packed)).extractall(tmp_path/'older', filter='data')
    ran = subprocess.run([sys.executable, '-c', OLDER, str(store.path), json.dumps(source(age=1, channel='51'))], capture_output=True, text=True,
                         env={**os.environ, 'PYTHONPATH': str(tmp_path/'older/src')})
    assert ran.returncode == 0, ran.stderr
    again = type(store)(store.path)  # And this version again after it: the erased note's notice went with it.
    assert not sql(again, 'SELECT 1 FROM personal_note_notices') and again.status()['notes'] == {'saved': 1}
