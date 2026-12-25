from contextlib import contextmanager

import pytest
from fastapi.testclient import TestClient

from fri.state.api import create_app
from fri.state.config import Settings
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


def request(store, source='message-1'):
    job = store.request('guild', 'member', source, 'https://discord.com/channels/1/2/3',
                        'Add a useful feature for our server')
    if job['state'] == 'awaiting_owner':
        store.review_decision(job['id'], 'intake', request_reference(job), 'approve', 'owner')
    return store.get(job['id'])


def proposed(store, sha='b' * 40, source='message-1'):
    request(store, source=source)
    job = store.claim()
    store.finish_build(job['id'], job['lease'], {
        'sha': sha, 'base_sha': job['base_sha'], 'branch': 'codex/test',
        'tests_passed': True, 'summary': 'A tested change'})
    return store.get(job['id'])
