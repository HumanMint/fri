from contextlib import contextmanager

import pytest
from fastapi.testclient import TestClient

from fri.state.api import create_app
from fri.state.config import Settings
from fri.state.repair_policy import FRI_POLICY, POLICY, REVIEW_EFFORT, REVIEW_MODEL, regression_path
from fri.state.reviews import request_reference


@pytest.fixture
def world(tmp_path):
    settings = Settings(tmp_path/'world.sqlite3', '123', '9', 'runtime-'+'x'*32, 'worker-'+'x'*32,
                        'deploy-'+'x'*32, workshop_channel_id='50', fri_token='fri-'+'x'*32,
                        agent_channels='51,52', agent_history_channels='51', agent_role_id='admin',
                        test_guild_id='777', test_channel_id='78')
    client = TestClient(create_app(settings))
    client.settings = settings
    return client, client.app.state.store


@pytest.fixture
def older(monkeypatch):
    """A controller from before gene #137 and #154, as far as summaries go: a summary going retires the member's own
    replies that drew on it, never what depends on it elsewhere, and a retired reply keeps any dependencies it had, as
    it knows of none. A covered rebuild carries only the member's own replies on to the new generation (gene #170). Its
    functions below are that release's own; everything else is this controller's code."""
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


LIVE = 'a' * 40


def proposal(job, sha='b' * 40, pr=7, base=LIVE, bot='gene'):
    """A finished change as Gene's coding worker sends it, for a claimed job."""
    verdict = {'decision': 'allow', 'reason': 'The existing contract excludes this; the change restores it.',
               'model': REVIEW_MODEL, 'effort': REVIEW_EFFORT}
    result = {'sha': sha, 'base_sha': base, 'branch': 'codex/request-' + job['id'], 'pr': pr, 'tests_passed': True,
              'url': f'https://github.com/HumanMint/{bot}/pull/{pr}', 'summary': 'A tested change'}
    if job['kind'] != 'repair':
        return {**result, 'review': verdict}
    return {**result, 'repair_verification': {
        'policy': FRI_POLICY if bot == 'fri' else POLICY, 'sha': sha, 'base_sha': base, 'request_ref': job['repair']['request_ref'],
        'baseline_passed': True, 'base_failed': True, 'candidate_passed': True, 'regression_hash': 'c' * 64,
        'regression_path': regression_path(job['id']), 'verification': verdict, 'review': dict(verdict)}}


def request(store, source='message-1'):
    job = store.request('guild', 'member', source, 'https://discord.com/channels/1/2/3',
                        'Add a useful feature for our server')
    if job['state'] == 'awaiting_owner':
        store.review_decision(job['id'], 'intake', request_reference(job), 'approve', 'owner')
    return store.get(job['id'])


def proposed(store, sha='b' * 40, source='message-1'):
    request(store, source=source)
    live = store.status()['active_sha']
    job = store.claim(live)
    store.finish_build(job['id'], job['lease'], proposal(job, sha, base=live))
    return store.get(job['id'])


def ship(store, job_id, live='b' * 40):
    """The owner's yes, a maintainer's release that holds the change, and the worker's word that it is live."""
    sha = store.get(job_id)['proposal']['sha']
    store.approve(job_id, sha, 'owner')
    release(store, live)
    store.open_work()  # The worker compares its changes with the release this names.
    store.settle_change(job_id, sha, 'live')
    return store.get(job_id)


def release(store, live, hold=None):
    """What the release script writes: another commit is live, and with `hold` its own mark."""
    with store.connection() as db:
        if live != store._setting(db, 'active_sha'):
            db.execute('UPDATE settings SET value=(SELECT value FROM settings WHERE key="active_sha") WHERE key="previous_sha"')
            db.execute('UPDATE settings SET value=? WHERE key="active_sha"', (live,))
        if hold is not None:
            db.execute('UPDATE settings SET value=? WHERE key="release_hold"', (hold,))
