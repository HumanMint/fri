"""gene #147, #148, #161, #162: what depends on a member's summary while an older controller serves this database.

A rollback window: an older controller, the live release say, knows nothing of the summaries other members' saved
replies, drafts and reminders depend on (fri #193, fri #216). Its withdrawals, erasures and rebuilds drop or replace a
member's summary the way they always have, and leave other members' copies of its words in place until this code
starts again and settles. Triggers on the summaries' own table, which it runs too, retire those copies the moment the
summary goes, as this controller does. A start also stops trusting a dependency whose summary an older controller took
without moving its generation (gene #148).
"""

import time
from contextlib import contextmanager

import pytest
from fastapi.testclient import TestClient

from fri.state.api import create_app
from fri.state.config import Settings
from state.test_dependent_writes import privacy_change, task_body, task_row
from state.test_fri_endings import source
from state.test_saved_dependencies import (
    SAID,
    dependencies,
    dm,
    holds,
    reminder,
    rows,
    work,
    written,
)
from state.test_summary_dependencies import depending, saved_reply
from state.test_summary_generation_retention import quoted, retired, summarized
from state.test_turn_withdrawal import (
    MARKER,
    claimed,
    post_turn,
    readable,
    save,
    turn,
    withdraw,
)

ASKED = 'the '+MARKER+' song from their raid, or another one?'


def make(path):
    settings = Settings(path, '123', '9', 'runtime-'+'x'*32, 'worker-'+'x'*32, 'deploy-'+'x'*32,
                        workshop_channel_id='50', fri_token='fri-'+'x'*32, agent_channels='51,52',
                        test_guild_id='777', test_channel_id='78')
    client = TestClient(create_app(settings))
    return client, client.app.state.store


@pytest.fixture
def world(tmp_path):
    return make(tmp_path/'window.sqlite3')


@pytest.fixture
def older(monkeypatch):
    """The live release (`34dbbb3`), before gene #137 and #154, as far as summaries go: a summary going retires the
    member's own replies that drew on it, never what depends on it elsewhere, and a retired reply keeps any dependencies
    it had, as it knows of none. A covered rebuild carries only the member's own replies on to the new generation (gene
    #170). Its functions below are that release's own; everything else is this controller's code, so the same events
    are also run with the real older code (see the PR)."""
    import fri.state.fri_member_summary as summaries

    def advance(db, guild, user, covered=False):
        db.execute('INSERT INTO fri_member_summary_generations VALUES (?,?,1) ON CONFLICT(guild_id, user_id) '
                   'DO UPDATE SET generation=generation+1', (guild, user))
        if covered:
            db.execute('UPDATE chat_turns SET summary_generation=(SELECT generation FROM fri_member_summary_generations '
                       'WHERE guild_id=? AND user_id=?) WHERE guild_id=? AND user_id=? AND summary_generation IS NOT NULL',
                       (guild, user, guild, user))
        else:
            retire(db, 'guild_id=? AND user_id=?', (guild, user))

    def retire(db, where, args=()):
        turns = f'({where}) AND summary_generation IS NOT NULL'
        db.execute("DELETE FROM chat_pending WHERE (guild_id,user_id,source_id) IN (SELECT guild_id,user_id,"
                   f"json_extract(NULLIF(source,''),'$.id') FROM chat_turns WHERE {turns})", args)
        db.execute(f'UPDATE chat_turns SET reply=?,verbatim=0,summary_generation=NULL WHERE {turns}',
                   (summaries.RETIRED, *args))

    @contextmanager
    def running():
        with monkeypatch.context() as patched:
            for name in ('retire_dependents', 'retire_writes'):
                patched.setattr(summaries, name, lambda *args, **kwargs: None)
            patched.setattr(summaries, 'advance', advance)
            patched.setattr(summaries, 'retire', retire)
            yield
    return running


def asking(client, generation, message_id='800', on='20'):
    """Member 30's music request in #51, whose reply repeats member `on`'s summary-derived one and leaves a question
    pending."""
    body = turn(source(age=1, user='30', channel='51'), 'fri play a song', user='30', reply=ASKED,
                reply_message_id=message_id, verbatim=True, summary_dependencies=depending(generation, on),
                provenance=[{'user_id': on, 'revision': 0}],
                clarification={'goal': 'play', 'topic': '', 'question': ASKED})
    saved = post_turn(client, body)
    assert saved.status_code == 200, saved.text


def verbatim(store, message_id):
    with store.connection() as db:
        return db.execute('SELECT verbatim FROM chat_turns WHERE reply_message_id=?', (message_id,)).fetchone()[0]


def pending(store, user='30'):
    with store.connection() as db:
        return db.execute('SELECT count(*) FROM chat_pending WHERE user_id=?', (user,)).fetchone()[0]


def inputs(store, user='30'):
    with store.connection() as db:
        return [row[0] for row in db.execute('SELECT input FROM chat_turns WHERE user_id=? ORDER BY id', (user,))]


def triggers(store):
    with store.connection() as db:
        return sorted(row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='trigger'"))


def without_triggers(store):
    """A database a release before these triggers wrote, and an older controller ran on."""
    with store.connection() as db:
        for name in triggers(store):
            db.execute(f'DROP TRIGGER {name}')


def drawing_on(store, user='40', conversation='public:52', on='20'):
    """Member `user`'s readable exchanges whose words drew on member `on`'s, so a summary of them names `on` too."""
    for text, age in (('i main a healer like they said', 7300), ('see you at the raid', 7250)):
        save(store, text, user=user, conversation=conversation, age=age, audience='server',
             provenance=[{'user_id': on, 'revision': 0}])
        with store.connection() as db:
            db.execute('UPDATE chat_turns SET at=? WHERE id=(SELECT max(id) FROM chat_turns)', (time.time()-age+1,))


def rebuilding(client, store, conversation='public:52'):
    """New readable exchanges of member 20's (in #52, unless said) and a build of them claimed: its claim, for finish."""
    readable(store, 'new plans over here', 5000, conversation=conversation)
    readable(store, 'and more of them', 4900, conversation=conversation)
    with store.connection() as db:
        db.execute("DELETE FROM fri_member_summary_calls WHERE user_id='20'")
    return claimed(client.app.state.agent)


def test_an_older_controllers_withdrawal_retires_replies_depending_on_that_summary_at_once(world, older):
    """gene #147: A's source is withdrawn on an older controller. A's own reply on A's summary goes, as it always did,
    and now so do B's reply repeating it and B's pending question, then and there rather than at the next start here.
    B's own words stay, and so does an ordinary reply."""
    client, store = world
    taken, generation = summarized(client, store)
    quoted(store, generation, conversation='public:51')
    asking(client, generation)
    plain = turn(source(age=2, user='40', channel='51'), 'hi', user='40', reply='hey', reply_message_id='802',
                 verbatim=True)
    assert post_turn(client, plain).status_code == 200
    assert pending(store) == 1
    with older():
        assert withdraw(client, taken).json()['removed'] == 1
    assert retired(saved_reply(store, '700')) and retired(saved_reply(store))
    assert verbatim(store, '800') == 0 and pending(store) == 0
    assert inputs(store) == ['fri play a song']
    assert (saved_reply(store, '802'), verbatim(store, '802')) == ('hey', 1)


def test_an_older_controllers_withdrawal_retires_writes_depending_on_that_summary_at_once(world, older):
    """gene #161: no privacy change, only a withdrawal, so gene #160's triggers don't fire. B's draft and reminder keep
    nothing of A's summary straight away and lose their links. B's other writes stay, and so does one drawn on B's own
    summary (gene #112)."""
    client, store = world
    taken, generation = summarized(client, store)
    kept_work = written(client, '/workspace/save', work(dm(1), depending(generation)))
    kept_reminder = written(client, '/social/reminders/prepare', reminder(dm(2), depending(generation)))
    other_work = written(client, '/workspace/save', work(dm(3), body='my own list'))
    own = written(client, '/social/reminders/prepare', {**reminder(dm(4), depending(0, '30')), 'body': 'own '+SAID})
    with older():
        withdraw(client, taken)
    works, reminders = rows(store, 'fri_work'), rows(store, 'fri_reminders')
    assert works[kept_work['id']]['version'] == 2 and MARKER not in works[kept_work['id']]['body']
    assert (reminders[kept_reminder['id']]['state'], reminders[kept_reminder['id']]['body']) == ('cancelled', '')
    assert works[other_work['id']]['body'] == 'my own list' and reminders[own['id']]['body'] == 'own '+SAID
    assert dependencies(store) == []


def test_an_older_controllers_rebuild_not_sent_the_old_summary_retires_what_depends_on_it_at_once(world, older):
    """A rebuild that wasn't sent the summary it replaces drops its lineage: a later withdrawal of what the old one drew
    on wouldn't find the new one. This controller retires what depended on the old one then, and now so does an older
    controller's."""
    from fri.state.fri_member_summary import finish
    client, store = world
    _, generation = summarized(client, store)
    asking(client, generation)
    written(client, '/workspace/save', work(dm(1), depending(generation)))
    written(client, '/social/reminders/prepare', reminder(dm(2), depending(generation)))
    claim_id, conversations, _ = rebuilding(client, store)
    with older():
        assert finish(client.app.state.agent, claim_id, 'they made new plans', 'completed', conversations, False)['kept']
    assert retired(saved_reply(store)) and pending(store) == 0
    assert not holds(store) and dependencies(store) == []


EVENTS = ['withdraw', 'disable', 'expire', 'rebuild', 'same-origin rebuild', 'covered rebuild']




TASK_EVENTS = {'older withdrawal': True, 'older privacy change': True, 'uncovered rebuild': True,
               'covered rebuild': False, 'covered rebuild, generation moved': True}


@pytest.mark.parametrize('event', TASK_EVENTS)
def test_an_older_controllers_summary_changes_cancel_the_tasks_that_drew_on_it_at_once(world, older, event):
    """A task drawn on member 20's summary (another member's, or their own) goes when the summary does, in the
    database's own triggers: withdrawn, replaced by a rebuild that kept less, or its member's privacy changed. A rebuild
    that keeps everything and moves nothing carries them on. A task drawn on nothing stays."""
    client, store = world
    taken, generation = summarized(client, store)
    theirs = written(client, '/social/tasks/schedule', task_body(dm(1), depending(generation)))['id']
    own = written(client, '/social/tasks/schedule', {**task_body(dm(2, '20'), kind='agent_task'), 'user_id': '20',
                                                      'summary_generation': generation})['id']
    plain = written(client, '/social/tasks/schedule', task_body(dm(3), body='stretch'))['id']
    with older(), store.connection() as db:
        if event == 'older withdrawal':
            withdraw(client, taken)
        elif event == 'older privacy change':
            privacy_change(store)
        else:
            if event == 'covered rebuild, generation moved':
                db.execute("INSERT INTO fri_member_summary_generations VALUES ('123','20',?) ON CONFLICT(guild_id,user_id) "
                           "DO UPDATE SET generation=excluded.generation", (generation+1,))
            through = 'through-1' if event == 'uncovered rebuild' else 'through+1'
            db.execute(f"UPDATE fri_member_summaries SET body=body||' more',through={through} WHERE user_id='20'")
    gone = TASK_EVENTS[event]
    expected = ('cancelled', '') if gone else ('scheduled', SAID)
    assert task_row(store, theirs) == expected and task_row(store, own)[0] == expected[0]
    assert task_row(store, plain) == ('scheduled', 'stretch')
    with store.connection() as db:
        assert bool(db.execute('SELECT 1 FROM fri_task_dependencies').fetchone()) != gone


def test_a_start_cancels_tasks_an_older_controller_left_on_a_summary_that_went_without_the_triggers(world):
    client, store = world
    taken, generation = summarized(client, store)
    item = written(client, '/social/tasks/schedule', task_body(dm(1), depending(generation)))['id']
    with store.connection() as db:
        for name in [row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='trigger'")]:
            db.execute(f'DROP TRIGGER {name}')
        db.execute("DELETE FROM fri_member_summaries WHERE user_id='20'")
    assert task_row(store, item) == ('scheduled', SAID)
    from fri.state.store import Store
    Store(store.path)
    assert task_row(store, item) == ('cancelled', '')
