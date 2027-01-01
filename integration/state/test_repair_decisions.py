"""Fri's own yes to a proven repair, and where the job goes from there, whatever restarts in between."""

import os
import time

import pytest
from fastapi.testclient import TestClient

from fri.fri_reviews import review_message
from fri.state import serve
from fri.state.api import create_app
from fri.state.config import Settings
from fri.state.repair_decisions import decide, undecided
from fri.state.repair_policy import ACTOR
from fri.state.repair_store import request
from fri.state.requester_notices import claim, finish
from fri.state.store import Conflict, Store
from state.conftest import LIVE, proposal
from state.test_api import headers
from state.test_repairs import payload, queued

SHA = 'b' * 40
QUESTION = 'found the bug, fixed it, and a second agent checked it. all tests pass. ok to go live with the next update?'


def seen(store, age=0):
    mark = store.path.parent/'fix-installer.seen'
    mark.touch()
    os.utime(mark, (time.time()-age,)*2)


def finished(store, base=LIVE, **extra):
    job = queued(store)
    store.finish_build(job['id'], job['lease'], {**proposal(job, base=base), **extra})
    return job['id']


def deciding(store):
    seen(store)
    return finished(store)


def row(store, job_id):
    with store.connection() as db:
        found = db.execute('SELECT * FROM repair_decisions WHERE job_id=?', (job_id,)).fetchone()
        return dict(found) if found else None


def installed(store, state, seconds=41, reason=None):
    """What the installer writes: never a job."""
    with store.connection() as db:
        db.execute('UPDATE repair_decisions SET state=?,restart_s=?,reason=coalesce(?,reason)', (state, seconds if state == 'live' else None, reason))
        if state == 'live':
            db.execute('UPDATE settings SET value=? WHERE key="active_sha"', (SHA,))


def yes(store, job_id, sha=SHA, works='!highlights'):
    return decide(store, job_id, sha, True, 'it only fixes that.', 'highlights stopped.', works)


def told(store, phase):
    """The next DM, sent and noted, and nothing after it, a restart included."""
    notice = store.claim_review_notice()
    assert notice['phase'] == phase
    store.finish_review_notice(notice['job']['id'], notice['lease'], '1', '2')
    assert Store(store.path).claim_review_notice() is None
    return notice


def text(notice):
    return review_message(notice)[0].description


def knocked(store):
    return (store.path.parent/'fix-request').exists()


@pytest.mark.parametrize('why', ['no_installer', 'silent_installer', 'symlink', 'other_base', 'coding_off', 'release'])
def test_without_an_installer_to_act_the_owner_is_asked_exactly_as_before(store, why):
    seen(store, age=16*60 if why == 'silent_installer' else 0)
    mark = store.path.parent/'fix-installer.seen'
    if why == 'no_installer':
        mark.unlink()
    if why == 'symlink':
        mark.rename(mark.with_suffix('.real'))
        mark.symlink_to(mark.with_suffix('.real'))
    job = queued(store)
    if why == 'coding_off':
        store.set_paused(True, 'owner')
    if why == 'release':
        with store.connection() as db:
            db.execute('UPDATE settings SET value="batch" WHERE key="release_hold"')
    store.finish_build(job['id'], job['lease'], proposal(job, base='c'*40 if why == 'other_base' else LIVE))
    assert row(store, job['id']) is None and undecided(store) is None
    notice = told(store, 'release')
    assert set(notice) == {'job', 'phase', 'reference', 'lease', 'coding', 'channel_id', 'message_id'}
    assert text(notice).startswith(QUESTION+'\n\n**What was asked')
    store.review_decision(job['id'], 'release', SHA, 'approve', 'owner')
    assert store.get(job['id'])['approved_by'] == 'owner' and not knocked(store)
    assert told(store, 'status')['job']['state'] == 'approved'


def test_fri_gets_the_one_job_and_the_question_waits(store):
    job_id = deciding(store)
    assert store.claim_review_notice() is None
    job = undecided(Store(store.path))
    reason = 'The existing contract excludes this; the change restores it.'
    assert job == {'id': job_id, 'sha': SHA, 'base_sha': LIVE, 'test': f'tests/features/test_repair_{job_id}.py',
                   'assessment': 'Assessment: the existing vote counter counts self votes.', 'checkers': [reason, reason]}
    assert store.get(job_id)['state'] == 'review' and not knocked(store)


def test_a_release_between_report_and_fix_changes_nothing(store):
    seen(store)
    job = queued(store)
    with store.connection() as db:
        db.execute('UPDATE settings SET value=? WHERE key="active_sha"', ('c'*40,))
    store.finish_build(job['id'], job['lease'], proposal(job, base='c'*40))
    assert undecided(store)['base_sha'] == 'c'*40 and yes(store, job['id']) == 'yes'


def test_a_live_fix_is_told_once_and_not_again_when_it_is_merged_and_released(store):
    job_id = deciding(store)
    assert yes(store, job_id) == 'yes' and knocked(store) and row(store, job_id)['reason'] == 'it only fixes that.'
    assert Store(store.path).claim_review_notice() is None and store.get(job_id)['state'] == 'review'
    installed(store, 'live')
    notice = told(store, 'live')
    job = notice['job']
    assert (job['state'], job['approved_by'], job['approved_sha']) == ('approved', ACTOR, SHA)
    assert text(notice) == (
        "**Fixed and live.** highlights stopped. i put it live myself, gene was away 41 seconds. if something's off, turn "
        'coding off in /fri, Settings, and tell your maintainer.')
    _, attachment, view = review_message(notice)
    assert attachment is None and [(item.label, item.url) for item in view.children] == [('See the code', job['proposal']['url'])]
    with store.connection() as db:
        assert db.execute('SELECT count(*) FROM audit WHERE action="approve" AND target=?', (job_id,)).fetchone()[0] == 1
        db.execute('UPDATE settings SET value=? WHERE key="active_sha"', ('e'*40,))
    [open_change] = store.open_work()['jobs']
    assert open_change['state'] == 'approved'
    store.settle_change(job_id, SHA, 'live')
    assert store.get(job_id)['state'] == 'deployed' and store.claim_review_notice() is None


def test_a_fix_taken_back_is_told_once_and_its_change_is_closed(store):
    job_id = deciding(store)
    yes(store, job_id)
    installed(store, 'taken_back')
    notice = told(store, 'taken_back')
    assert text(notice) == (
        "**Didn't work out.** i put a fix live and gene didn't take it well, so the old version is back. coding is off "
        'now: nothing starts by itself until you turn it on in /fri, Settings.')
    assert store.open_work()['jobs'][0]['state'] == 'rejected'
    store.settle_change(job_id, SHA, 'closed')
    assert store.claim_review_notice() is None


@pytest.mark.parametrize('seconds,away', [(119, '119 seconds'), (125, 'about 2 minutes'), (None, 'for a bit')])
def test_how_long_gene_was_away(store, seconds, away):
    yes(store, deciding(store))
    installed(store, 'live', seconds)
    assert f'gene was away {away}.' in text(store.claim_review_notice())


@pytest.mark.parametrize('answer,shown', [
    ('it does more than the fix.', 'it does more than the fix.'), ('', "i wasn't sure about it."),
    ('<@123> asked for it.', "i wasn't sure about it."), ('see 123456789012345678', "i wasn't sure about it."),
    ('@everyone look', "i wasn't sure about it."), ('x'*301, "i wasn't sure about it.")])
def test_a_no_asks_the_owner_with_the_reason(store, answer, shown):
    job_id = deciding(store)
    assert decide(store, job_id, SHA, False, answer, '', '') == 'no' and not knocked(store)
    notice = told(store, 'release')
    assert text(notice).startswith(f"{QUESTION} i didn't do it by myself: {shown}\n\n")
    store.review_decision(job_id, 'release', SHA, 'approve', 'owner')
    assert store.get(job_id)['approved_by'] == 'owner'


def test_what_the_installer_refuses_goes_to_the_owner_with_its_reason(store):
    yes(store, deciding(store))
    installed(store, 'refused', None, 'the checks on the change were red.')
    assert "i didn't do it by myself: the checks on the change were red." in text(told(store, 'release'))


@pytest.mark.parametrize('answered,age,reason', [
    (False, 3601, "i didn't get to it within an hour."), (True, 86401, "it couldn't go live within a day.")])
def test_silence_ends_in_the_question(store, answered, age, reason):
    job_id = deciding(store)
    if answered:
        yes(store, job_id)
    with store.connection() as db:
        db.execute('UPDATE repair_decisions SET at=at-?', (age-60,))
    assert store.claim_review_notice() is None
    with store.connection() as db:
        db.execute('UPDATE repair_decisions SET at=at-60')
    assert reason in text(told(Store(store.path), 'release'))
    assert yes(store, job_id) == 'no' and undecided(store) is None  # Too late now.


@pytest.mark.parametrize('answer,state', [('approve', 'approved'), ('reject', 'rejected')])
def test_a_bigger_fix_is_never_fris_to_decide(store, answer, state):
    """The worker's `owner_only`, with everything else in place that would start a decision (see `deciding`)."""
    seen(store)
    job_id = finished(store, owner_only=True)
    assert row(store, job_id) is None and undecided(store) is None
    with pytest.raises(ValueError):
        yes(store, job_id)
    assert not knocked(store)
    assert text(told(store, 'release')).startswith('A tested change\n**tested:** ')
    with pytest.raises(Conflict):
        store.review_decision(job_id, 'release', 'd'*40, answer, 'owner')
    store.review_decision(job_id, 'release', SHA, answer, 'owner')
    job = store.get(job_id)
    assert (job['state'], job['approved_sha']) == (state, SHA if answer == 'approve' else None) and not knocked(store)


@pytest.mark.parametrize('looked', [False, True])
def test_a_decision_already_open_for_a_bigger_fix_ends_as_the_owners_question(store, looked):
    job_id = deciding(store)
    assert row(store, job_id)['state'] == 'deciding'
    with store.connection() as db:
        db.execute("UPDATE jobs SET proposal=json_set(proposal,'$.owner_only',json('true'))")
    if looked:
        assert undecided(store) is None
    assert yes(store, job_id) == 'no' and not knocked(store)
    notice = told(store, 'release')
    assert notice['fix']['reason'] == 'something changed while i was checking it.'
    assert text(notice).startswith('A tested change\n**tested:** ') and notice['fix']['reason'] not in text(notice)


@pytest.mark.parametrize('change', ['off', 'release', 'other_live', 'no', 'erased', 'feature', 'evidence', 'other_sha'])
@pytest.mark.parametrize('answered', [False, True])
def test_a_yes_holds_only_for_the_exact_commit_as_everything_stands(store, change, answered):
    """Before the answer it makes the yes a no; after it the job no longer is what the installer accepts."""
    job_id = deciding(store)
    if answered:
        assert yes(store, job_id) == 'yes'
    if change == 'off':
        store.set_paused(True, 'owner')
    elif change == 'no':
        store.review_decision(job_id, 'release', SHA, 'reject', 'owner')
    elif change == 'erased':
        store.erase_user('20')
    else:
        with store.connection() as db:
            db.execute({'release': 'UPDATE settings SET value="batch" WHERE key="release_hold"',
                        'other_live': f'UPDATE settings SET value="{"c"*40}" WHERE key="active_sha"',
                        'feature': 'UPDATE jobs SET kind="feature"',
                        'evidence': "UPDATE jobs SET proposal=json_set(proposal,'$.repair_verification.base_failed',0)",
                        'other_sha': f"UPDATE jobs SET proposal=json_set(proposal,'$.sha','{'d'*40}')"}[change])
    assert yes(store, job_id) == ('yes' if answered else 'no')
    if not answered:
        assert not knocked(store)
    job, fix = store.get(job_id), row(store, job_id)
    if change in ('no', 'erased'):
        assert job['state'] == 'rejected' and store.open_work()['jobs'][0]['state'] == 'rejected'
        assert store.claim_review_notice()['phase'] == 'status'
        if change == 'erased' and answered:
            assert (fix['reason'], fix['wrong'], fix['works']) == ('', '', '')
    elif not answered:
        assert 'something changed while i was checking it.' in text(told(store, 'release'))
    assert job['approved_sha'] is None


def test_what_changed_before_fri_looked_costs_no_model_call(store):
    deciding(store)
    store.set_paused(True, 'owner')
    assert undecided(store) is None
    assert 'something changed while i was checking it.' in text(told(store, 'release'))


def test_no_other_commit_or_job_can_be_answered(store):
    job_id = deciding(store)
    for job, sha in ((job_id, 'd'*40), ('0'*12, SHA)):
        with pytest.raises(ValueError):
            yes(store, job, sha)
    assert yes(store, job_id) == 'yes'
    assert decide(store, job_id, SHA, False, 'changed my mind.', '', '') == 'yes'  # The first answer stands.
    assert row(store, job_id)['reason'] == 'it only fixes that.'


@pytest.mark.parametrize('works,kept', [('skipping a song', 'skipping a song'), ('x'*61, ''), ('<#123> posts', ''),
                                        ('two\nlines', 'two lines')])
def test_what_works_again_is_short_and_points_at_nobody(store, works, kept):
    job_id = deciding(store)
    yes(store, job_id, works=works)
    assert row(store, job_id)['works'] == kept


def test_the_note_to_the_installer_is_made_again_and_never_through_a_link(store):
    job_id = deciding(store)
    note, elsewhere = store.path.parent/'fix-request', store.path.parent/'elsewhere'
    note.symlink_to(elsewhere)
    assert yes(store, job_id) == 'yes' and not elsewhere.exists()
    note.unlink()
    Store(store.path).claim_review_notice()  # A stop between the yes and its note: the next pass makes it.
    assert note.is_file() and note.stat().st_size == 0


@pytest.mark.parametrize('ended', ['review', 'no', 'erased', 'late', 'approved', 'approved_then_no', 'approved_then_erased'])
@pytest.mark.parametrize('state,after', [('live', 'approved'), ('taken_back', 'rejected')])
def test_what_gene_really_runs_counts_whatever_happened_during_the_switch(store, ended, state, after):
    job_id = deciding(store)
    yes(store, job_id)
    if ended.startswith('approved_then'):
        store.review_decision(job_id, 'release', SHA, 'approve', 'owner')
    if ended.endswith('erased'):
        store.erase_user('20')
    elif ended == 'approved_then_no':
        store.reject(job_id, 'owner')
    elif ended == 'late':
        with store.connection() as db:
            db.execute('UPDATE repair_decisions SET at=at-90000')
        told(store, 'release')
    elif ended != 'review':
        store.review_decision(job_id, 'release', SHA, 'reject' if ended == 'no' else 'approve', 'owner')
    if ended.endswith(('no', 'erased')):  # And the fixer already closed its pull request.
        store.settle_change(job_id, SHA, 'closed')
        assert not store.open_work()['jobs']
    installed(store, state)
    told(store, state)
    job = store.get(job_id)
    assert job['state'] == after and (state == 'taken_back' or job['approved_sha'] == SHA)
    if state == 'live':
        assert [change['state'] for change in store.open_work()['jobs']] == ['approved']  # Nothing hides it from main.
        assert job['approved_by'] == ACTOR


@pytest.mark.parametrize('approved', [False, True])
def test_an_owners_no_after_the_fix_went_live_stays(store, approved):
    job_id = deciding(store)
    yes(store, job_id)
    if approved:
        store.review_decision(job_id, 'release', SHA, 'approve', 'owner')
    installed(store, 'live')
    told(store, 'live')
    store.reject(job_id, 'owner')
    for _ in range(2):
        store.claim_review_notice()
    assert store.get(job_id)['state'] == 'rejected'


@pytest.mark.parametrize('answer', [True, False])
def test_an_erasure_while_the_model_reads_keeps_its_words_out(store, answer):
    job_id = deciding(store)
    assert undecided(store)
    store.erase_user('20')
    assert decide(store, job_id, SHA, answer, 'it only fixes that.', 'highlights stopped.', '!highlights') == 'no'
    fix = row(store, job_id)
    assert (fix['reason'], fix['wrong'], fix['works']) == ('something changed while i was checking it.', '', '')


def test_a_no_keeps_only_its_reason(store):
    job_id = deciding(store)
    decide(store, job_id, SHA, False, 'it does more.', 'highlights stopped.', '!highlights')
    fix = row(store, job_id)
    assert (fix['reason'], fix['wrong'], fix['works']) == ('it does more.', '', '')


def test_an_erasure_after_live_takes_the_words_and_leaves_the_fix(store):
    job_id = deciding(store)
    yes(store, job_id)
    installed(store, 'live')
    store.erase_user('20')  # Even before the job was moved.
    assert store.get(job_id)['state'] == 'review'
    notice = told(store, 'live')
    assert text(notice).startswith('**Fixed and live.** i put it live myself')
    assert notice['job']['state'] == 'approved' and not notice['told']


def test_an_erasure_after_the_dm_only_edits_it(store):
    job_id = deciding(store)
    yes(store, job_id)
    installed(store, 'live')
    assert not told(store, 'live')['told']
    store.erase_user('20')
    notice = told(store, 'live')
    assert notice['told'] and 'highlights' not in text(notice) and notice['message_id'] == '2'
    assert store.get(job_id)['state'] == 'approved'


def test_a_live_fix_that_no_longer_merges_says_so(store):
    job_id = deciding(store)
    yes(store, job_id)
    installed(store, 'live')
    told(store, 'live')
    store.settle_change(job_id, SHA, 'changed')
    assert text(told(store, 'status')) == (
        "this fix is live, but gene's next version changed the same spot. a maintainer has to add it there before the next "
        'update.')


def test_the_reporter_of_a_live_fix_can_be_told_once(store):
    job_id = deciding(store)
    yes(store, job_id)
    with pytest.raises(Conflict):
        claim(store, job_id, 'owner')
    installed(store, 'live')
    store.claim_review_notice()
    lease = claim(store, job_id, 'owner')['lease']
    assert finish(store, job_id, lease, 'sent', '55') == {'state': 'sent', 'reason': None}
    with pytest.raises(Conflict, match='already told'):
        claim(Store(store.path), job_id, 'owner')


def test_a_newer_release_ends_the_reply_to_the_reporter(store):
    job_id = deciding(store)
    yes(store, job_id)
    installed(store, 'live')
    store.claim_review_notice()
    with store.connection() as db:
        db.execute('UPDATE settings SET value=? WHERE key="active_sha"', ('e'*40,))
    with pytest.raises(Conflict, match='newer release'):
        claim(store, job_id, 'owner')


def test_an_older_controller_and_this_one_open_the_same_database(store):
    """An older one doesn't know the table. This one adds it to its database, and its erasures still reach it."""
    with store.connection() as db:
        db.execute('DROP TABLE repair_decisions')  # As that controller left it, its trigger gone with the job's.
        db.execute('DROP TRIGGER repair_decisions_erased')
    seen(store)
    job_id = finished(newer := Store(store.path))
    yes(newer, job_id)
    with store.connection() as db:  # What an older erasure writes.
        db.execute('UPDATE jobs SET state="rejected",source_id=? WHERE id=?', ('erased:'+job_id, job_id))
    fix = row(Store(store.path), job_id)
    assert (fix['reason'], fix['wrong'], fix['works'], fix['state']) == ('', '', '', 'yes')


def test_only_fri_reaches_the_decision(tmp_path):
    settings = Settings(tmp_path/'api.sqlite3', '123', '10', 'runtime-'+'x'*32, 'worker-'+'x'*32, 'deploy-'+'x'*32,
                        workshop_channel_id='1', agent_channels='1', fri_token='fri-'+'x'*32)
    app = create_app(settings)
    client, store = TestClient(app), app.state.store
    store.bootstrap(LIVE)
    store.set_paused(False, 'owner')
    answer = {'sha': SHA, 'yes': True, 'reason': 'fine.', 'wrong': 'it stopped.', 'works': '!play'}
    for role in ('runtime', 'worker', 'deploy'):
        assert client.post('/repairs/undecided', headers=headers(role)).status_code == 401
        assert client.post('/repairs/'+'0'*12+'/decide', headers=headers(role), json=answer).status_code == 401
    outside = serve.Allowlist(app, serve.RED_ROUTES+serve.WORKER_ROUTES).allowed
    assert not any(route.fullmatch(path) for route in outside for path in ('/repairs/undecided', '/repairs/'+'0'*12+'/decide'))
    seen(store)
    assert client.post('/repairs/undecided', headers=headers('fri')).json() is None
    job_id = request(store, payload())['id']
    job = store.claim(LIVE)
    store.finish_build(job_id, job['lease'], proposal(job))
    assert client.post('/repairs/undecided', headers=headers('fri')).json()['id'] == job_id
    assert client.post(f'/repairs/{job_id}/decide', headers=headers('fri'), json={**answer, 'sha': 'd'*40}).status_code == 400
    assert client.post(f'/repairs/{job_id}/decide', headers=headers('fri'), json=answer).json() == {'state': 'yes'}
    assert client.get(f'/requests/{job_id}', headers=headers('fri')).json()['state'] == 'review'
    scope = {'guild_id': '123', 'user_id': '20', 'channel_id': '1', 'conversation_id': 'public:1'}

    def read():
        """Everything Fri's model and the panels read a job's state from."""
        context = client.post('/chat/context', headers=headers('fri'), json=scope).json()
        jobs = [client.get(f'/requests/{job_id}', headers=headers('fri')).json(), *context['your_gene_requests' if
                'your_gene_requests' in context else 'requests'], *client.get('/requests', headers=headers('fri')).json(),
                *client.post('/repairs/recent', headers=headers('fri'), json=scope).json()['repairs']]
        assert len(jobs) == 4 and not any('works' in job for job in jobs[1:])  # It may come from a report in a DM.
        return {(job['state'], job.get('result') or '') for job in jobs}

    assert read() == {('review', '')}
    installed(store, 'live')
    store.claim_review_notice()
    assert store.get(job_id)['state'] == 'approved' and read() == {('deployed', 'fri put it live after its own check.')}
    assert client.get(f'/requests/{job_id}', headers=headers('fri')).json()['works'] == '!play'
    with store.connection() as db:
        db.execute('UPDATE jobs SET state="rejected"')
    installed(store, 'taken_back')
    assert read() == {('rejected', "fri put it live after its own check, but gene didn't take it well, so it was taken back.")}
