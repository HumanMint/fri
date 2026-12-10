"""fri #216: what a turn keeps from Fri's replies that drew on another member's summary, beyond its own reply.

1. A member's saved exchanges come back as history. One whose reply depended on a summary (the member's own, or another
   member's through an echo or a reply of Fri's it answered) reports those summaries, when Fri asks, so a turn reading
   it as history depends on them in turn (`summaries`, beside nothing the model reads).
2. Saved work and reminders the model wrote take the turn's `summary_dependencies`, are refused once one moves, inside
   the write's own transaction, and keep them: a summary going later retires what they hold of it.

Both behind the optional capability `saved-dependencies`. An older Fri asks for and sends neither: answered as before.
"""

import pytest
from fastapi.testclient import TestClient

from fri.state.api import create_app
from fri.state.config import Settings
from state.test_api import headers
from state.test_fri_endings import source
from state.test_summary_dependencies import depending, repeated, saved_reply
from state.test_summary_generation_retention import lapsed, quoted, retired, summarized
from state.test_turn_withdrawal import (
    MARKER,
    summary_generation_now,
    withdraw,
)

THEIRS = {'guild_id': '123', 'channel_id': '50', 'conversation_id': 'private:19', 'user_id': '30'}
SAID = 'bring the '+MARKER


@pytest.fixture
def world(tmp_path):
    settings = Settings(tmp_path/'saved.sqlite3', '123', '9', 'runtime-'+'x'*32, 'worker-'+'x'*32,
                        'deploy-'+'x'*32, workshop_channel_id='50', fri_token='fri-'+'x'*32,
                        agent_channels='51,52', test_guild_id='777', test_channel_id='78')
    client = TestClient(create_app(settings))
    return client, client.app.state.store


def history(client, user='30', conversation='public:51', **asked):
    channel = conversation.split(':')[1] if conversation.startswith('public:') else '50'
    answer = client.post('/chat/context', headers=headers('fri'), json={
        'guild_id': '123', 'channel_id': channel, 'conversation_id': conversation, 'user_id': user,
        'profiles': True, 'summaries': True, **asked})
    assert answer.status_code == 200, answer.text
    return answer.json()


def dm(age=1, user='30'):
    return source(age=age, user=user, channel='19', guild=None)


def work(said, dependencies=None, body=SAID, **extra):
    return {**THEIRS, 'source': said, 'revision': 0, 'work_id': '', 'version': 0, 'title': 'raid notes',
            'body': body, 'state': 'open', 'request_text': 'save that as a draft',
            **({} if dependencies is None else {'summary_dependencies': dependencies}), **extra}


def reminder(said, dependencies=None, body=SAID):
    from state.test_fri_social import future
    return {**THEIRS, 'source': said, 'revision': 0, 'body': body, 'local_time': future(), 'timezone': 'UTC',
            **({} if dependencies is None else {'summary_dependencies': dependencies})}


WRITES = [('/workspace/save', work, 'fri_work'), ('/social/reminders/prepare', reminder, 'fri_reminders')]


def written(client, route, body):
    answer = client.post(route, headers=headers('fri'), json=body)
    assert answer.status_code == 200, answer.text
    return answer.json()


def rows(store, table):
    with store.connection() as db:
        return {row['id']: dict(row) for row in db.execute(f'SELECT * FROM {table}')}


def holds(store):
    """Whether any saved work or reminder still holds the summary's words."""
    return MARKER in str(rows(store, 'fri_work')) + str(rows(store, 'fri_reminders'))


def test_history_reports_the_summaries_each_saved_exchange_drew_on(world):
    """Item 1: B's saved reply that repeated A's summary-derived echo says so when it comes back as B's history."""
    client, store = world
    _, generation = summarized(client, store)
    quoted(store, generation, conversation='public:51')  # Member 20's own reply on their summary.
    repeated(client, generation)  # Member 30's, depending on it.
    plain = history(client)['turns']
    asked = history(client, dependencies=True)['turns']
    assert [turn.get('summaries') for turn in asked] == [depending(generation)]
    assert history(client, '20', dependencies=True)['turns'][-1]['summaries'] == depending(generation)
    # Nothing else in the answer changes, and without asking nothing does at all.
    assert [{k: v for k, v in turn.items() if k != 'summaries'} for turn in asked] == plain
    assert 'summaries' not in str(plain) and 'summaries' not in str(history(client, '20')['turns'])


def test_a_history_read_retires_an_exchange_whose_summary_lapsed_first(world):
    """As the sources lookup does (gene #120): a lapsed summary goes before the turns are read, taking what drew on it."""
    client, store = world
    _, generation = summarized(client, store)
    repeated(client, generation)
    lapsed(store)
    [turn] = history(client, dependencies=True)['turns']
    assert retired(turn['reply']) and 'summaries' not in turn
    assert summary_generation_now(store) != generation and retired(saved_reply(store))


@pytest.mark.parametrize('route,body,table', WRITES)
def test_a_write_depending_on_a_withdrawn_summary_is_refused(world, route, body, table):
    """Item 2: B's write lands after A's summary source was withdrawn; nothing is kept."""
    client, store = world
    taken, generation = summarized(client, store)
    withdraw(client, taken)
    refused = client.post(route, headers=headers('fri'), json=body(dm(), depending(generation)))
    assert refused.status_code == 409 and MARKER not in refused.text
    assert rows(store, table) == {}
    written(client, route, body(dm(2), depending(summary_generation_now(store))))
    written(client, route, body(dm(3)))  # An older Fri sends none: as before.
    assert len(rows(store, table)) == 2


@pytest.mark.parametrize('route,body,table', WRITES)
def test_a_write_depending_on_a_summary_that_lapsed_since_is_refused(world, route, body, table):
    client, store = world
    _, generation = summarized(client, store)
    lapsed(store)
    assert client.post(route, headers=headers('fri'), json=body(dm(), depending(generation))).status_code == 409
    assert rows(store, table) == {} and summary_generation_now(store) != generation


def test_writes_depending_on_a_summary_go_when_it_does(world):
    """Item 2's other half: written while A's summary was current, B's work and reminder keep nothing of it once it
    goes. Their other writes stay."""
    client, store = world
    taken, generation = summarized(client, store)
    kept_work = written(client, '/workspace/save', work(dm(1), depending(generation)))
    kept_reminder = written(client, '/social/reminders/prepare', reminder(dm(2), depending(generation)))
    other_work = written(client, '/workspace/save', work(dm(3), body='my own list'))
    other_reminder = written(client, '/social/reminders/prepare', reminder(dm(4), body='stretch'))
    assert withdraw(client, taken).json()['removed'] == 1
    assert not holds(store)
    works, reminders = rows(store, 'fri_work'), rows(store, 'fri_reminders')
    assert works[kept_work['id']]['version'] == 2 and works[kept_work['id']]['body'] != SAID
    assert (reminders[kept_reminder['id']]['state'], reminders[kept_reminder['id']]['body']) == ('cancelled', '')
    assert works[other_work['id']]['body'] == 'my own list' and reminders[other_reminder['id']]['body'] == 'stretch'
    assert MARKER not in str(history(client, conversation='private:19')['loops'])


@pytest.mark.parametrize('erase', ['disable', 'erase_user', 'clear_chats'])
def test_the_summarized_members_privacy_change_retires_dependent_writes(world, erase):
    client, store = world
    _, generation = summarized(client, store)
    written(client, '/workspace/save', work(dm(1), depending(generation)))
    written(client, '/social/reminders/prepare', reminder(dm(2), depending(generation)))
    if erase == 'disable':
        store.personal_control('20', 'disable')
    else:
        getattr(store, erase)('20')
    assert not holds(store)


def dependencies(store):
    with store.connection() as db:
        return [tuple(row) for table in ('fri_work_dependencies', 'fri_reminder_dependencies')
                for row in db.execute(f'SELECT * FROM {table}')]


def test_dependencies_on_writes_are_checked_and_bounded(world):
    client, _ = world
    for route, body, _ in WRITES:
        for dependencies in ([{'user_id': 'x', 'generation': 0}], [{'user_id': '20', 'generation': -1}],
                             [{'user_id': '20', 'generation': 0, 'text': MARKER}],
                             [{'user_id': str(i), 'generation': 0} for i in range(1, 202)]):
            assert client.post(route, headers=headers('fri'), json=body(dm(), dependencies)).status_code == 422


def test_a_writers_forget_me_takes_their_writes_dependencies_too(world):
    client, store = world
    _, generation = summarized(client, store)
    written(client, '/workspace/save', work(dm(1), depending(generation)))
    written(client, '/social/reminders/prepare', reminder(dm(2), depending(generation)))
    store.personal_control('30', 'disable')
    with store.connection() as db:
        assert [db.execute(f'SELECT count(*) FROM {table}').fetchone()[0]
                for table in ('fri_work_dependencies', 'fri_reminder_dependencies')] == [0, 0]


def test_an_older_controllers_privacy_change_retires_dependent_writes_at_once(world):
    """Delta review of the 2026-10-30 release: an older controller, which knows nothing of these links, moves A's
    privacy revision the way it always has. The database's triggers retire B's writes and drop the links naming A
    then and there, so nothing identifying A outlives the change during a rollback window."""
    client, store = world
    _, generation = summarized(client, store)
    written(client, '/workspace/save', work(dm(1), depending(generation)))
    written(client, '/social/reminders/prepare', reminder(dm(2), depending(generation)))
    assert holds(store) and dependencies(store)
    with store.connection() as db:  # The older controller's own statement for a privacy change.
        db.execute("INSERT INTO chat_revisions VALUES ('20',1) ON CONFLICT(user_id) DO UPDATE SET revision=revision+1")
    assert not holds(store) and dependencies(store) == []
    assert len(rows(store, 'fri_work')) == 1 and len(rows(store, 'fri_reminders')) == 1


