"""Repairs start by themselves, and stop at the owner: no evidence, retry or answer of the worker replaces their yes."""

import time
from itertools import count

import pytest
from fastapi.testclient import TestClient

from fri.state.api import create_app
from fri.state.config import Settings
from fri.state.repair_store import request
from fri.state.reviews import request_reference
from fri.state.store import Conflict, Store
from state.conftest import LIVE, proposal, proposed, release
from state.conftest import request as feature

NEXT = 'd' * 40
MESSAGES = count()


def payload(user='20', channel='1', guild='123', offset=0):
    # The counter keeps two messages from the same millisecond apart, as Discord's own ids do.
    stamp = (int((time.time() + offset) * 1000 - 1420070400000) << 22) + next(MESSAGES)
    return {'guild_id': guild, 'user_id': user, 'channel_id': channel, 'conversation_id': 'public:' + channel,
            'revision': 0, 'body': 'Assessment: the existing vote counter counts self votes.',
            'source': {'kind': 'discord_message', 'id': str(stamp), 'user_id': user, 'display_name': 'Member',
                       'channel_id': channel, 'guild_id': guild}}


def queued(store, **where):
    result = request(store, payload(**where))
    assert result['accepted'], result
    job = store.claim(LIVE)
    assert job['id'] == result['id'] and job['kind'] == 'repair' and job['intake_approved_by'] is None
    return job


def offered(store):
    job = queued(store)
    store.finish_build(job['id'], job['lease'], proposal(job))
    return store.get(job['id'])


def test_a_finished_repair_waits_for_the_owners_yes_to_its_exact_commit(store):
    job = offered(store)
    assert job['state'] == 'review' and job['approved_by'] is None and job['approved_sha'] is None
    assert store.claim_deploy() is None and store.claim_review_notice()['phase'] == 'release'
    for reference in ('b' * 7, 'c' * 40, request_reference(job)):
        with pytest.raises(Conflict):
            store.review_decision(job['id'], 'release', reference, 'approve', 'owner')
    store.review_decision(job['id'], 'release', 'b' * 40, 'approve', 'owner')
    saved = store.get(job['id'])
    assert (saved['state'], saved['approved_by'], saved['approved_sha']) == ('approved', 'owner', 'b' * 40)


@pytest.mark.parametrize('field,value', [
    ('base_failed', False), ('base_failed', 'true'), ('candidate_passed', False), ('baseline_passed', False),
    ('sha', NEXT), ('base_sha', NEXT), ('policy', 'anything'), ('request_ref', 'a' * 64), ('regression_hash', ''),
    ('regression_hash', 10**63), ('regression_path', 'tests/test_api.py'), ('review', None), ('verification', 'allow'),
    ('review', {'decision': 'manual'})])
def test_incomplete_evidence_never_reaches_the_owner(store, field, value):
    job = queued(store)
    change = proposal(job)
    change['repair_verification'][field] = value
    with pytest.raises(ValueError, match='evidence'):
        store.finish_build(job['id'], job['lease'], change)
    assert store.get(job['id'])['state'] == 'building'


@pytest.mark.parametrize('stage', ['verification', 'review'])
@pytest.mark.parametrize('field,value', [('decision', 'manual'), ('model', 'gpt-6.2-sol'), ('model', ['x']),
                                         ('effort', 'low'), ('reason', 'ok')])
def test_only_the_agreed_checkers_complete_yes_counts(store, stage, field, value):
    job = queued(store)
    change = proposal(job)
    change['repair_verification'][stage] = {**change['repair_verification'][stage], field: value}
    with pytest.raises(ValueError, match='evidence'):
        store.finish_build(job['id'], job['lease'], change)


@pytest.mark.parametrize('field,value', [
    ('sha', 'b' * 7), ('base_sha', 'b' * 40), ('tests_passed', False), ('branch', 'main'), ('branch', 'codex/request-other'),
    ('pr', '7'), ('pr', True), ('url', 'https://example.com/pull/7'), ('review', {'decision': 'allow'}), ('review', None)])
def test_a_feature_needs_its_own_checked_pull_request(store, field, value):
    feature(store)
    job = store.claim(LIVE)
    with pytest.raises(ValueError):
        store.finish_build(job['id'], job['lease'], {**proposal(job), field: value})
    assert store.get(job['id'])['state'] == 'building'


@pytest.mark.parametrize('outcome,state,result', [
    ('works_as_designed', 'closed', 'not a bug: the counter skips self votes.'),
    ('duplicate', 'closed', 'reported before: the counter skips self votes.'),
    ('needs_attention', 'needs_attention', 'the counter skips self votes.'),
    ('failed', 'failed', 'the counter skips self votes.')])
def test_an_answer_without_a_change_ends_the_job_and_tells_the_owner_why(store, outcome, state, result):
    job = queued(store)
    store.finish_build(job['id'], job['lease'], None, 'the counter skips self votes.', outcome)
    saved = store.get(job['id'])
    assert (saved['state'], saved['result'], saved['proposal']) == (state, result, None)
    assert store.claim(LIVE) is None and store.claim_review_notice()['phase'] == 'status'


def test_a_feature_told_as_a_fault_waits_for_the_owners_tap(store):
    job = queued(store)
    store.finish_build(job['id'], job['lease'], None, 'nothing like this exists yet.', 'feature')
    saved = store.get(job['id'])
    assert (saved['state'], saved['kind']) == ('awaiting_owner', 'feature')
    assert saved['result'] == 'new feature, not a bug. nothing like this exists yet.'
    assert store.claim(LIVE) is None and not store.open_work()['claimable']
    notice = store.claim_review_notice()
    assert notice['phase'] == 'intake'
    store.review_decision(job['id'], 'intake', notice['reference'], 'approve', 'owner')
    again = store.claim(LIVE)
    assert (again['id'], again['kind'], again['intake_approved_by']) == (job['id'], 'feature', 'owner')


def test_a_job_the_plan_had_no_room_for_goes_back_with_what_it_spent(store):
    job = queued(store)
    for attempt, cost in (('one', 800_000), ('one', 800_000), ('two', 400_000)):
        store.add_usage(job['id'], job['lease'], attempt, 'claude-opus-5-6', {}, 'claude_plan', cost)
    assert job['cost_micros'] == 0
    store.finish_build(job['id'], job['lease'], None, 'claude is busy.', 'waiting')
    assert store.get(job['id'])['state'] == 'queued' and not store.get(job['id'])['result']
    again = store.claim(LIVE)
    assert again['id'] == job['id'] and again['lease'] != job['lease'] and again['cost_micros'] == 1_200_000
    with pytest.raises(Conflict):
        store.finish_build(job['id'], job['lease'], proposal(job))  # The earlier try is over.
    assert store.status()['claude_spend_guard'] is False


def test_a_repeated_answer_changes_nothing_and_a_contradicting_one_undoes_nothing(store):
    job = queued(store)
    for _ in range(2):
        store.finish_build(job['id'], job['lease'], proposal(job))
    store.finish_build(job['id'], job['lease'], None, 'the worker stopped.')
    with pytest.raises(Conflict):
        store.finish_build(job['id'], job['lease'], proposal(job, 'c' * 40))
    store.approve(job['id'], 'b' * 40, 'owner')
    store.finish_build(job['id'], job['lease'], proposal(job))
    saved = store.get(job['id'])
    assert (saved['state'], saved['approved_sha'], saved['result']) == ('approved', 'b' * 40, '')


def test_the_same_report_counts_once_and_two_checks_a_day_are_the_limit(store):
    first = payload()
    job_id = request(store, first)['id']
    assert Store(store.path).get(job_id)['state'] == 'queued'
    again = request(store, first)
    assert (again['id'], again['duplicate']) == (job_id, True)
    job = store.claim(LIVE)
    store.finish_build(job['id'], job['lease'], None, 'could not show it.', 'needs_attention')
    second = payload(user='21')
    second['source']['id'] = str(int(first['source']['id']) + 1)
    assert request(store, second)['accepted'] and store.get(job_id)['state'] == 'needs_attention'
    third = request(store, payload(user='22'))
    assert not third['accepted'] and third['reason'].startswith('two checks already ran today')
    asked = store.request('123', '30', 'gene-error:1', '', 'Assessment: self votes count.')  # What Fri sends instead.
    assert asked['result'] == 'two checks already ran today, so this one needs your yes.'
    store.review_decision(asked['id'], 'intake', request_reference(asked), 'approve', 'owner')
    assert not store.get(asked['id'])['result']


def test_with_coding_off_nothing_starts_and_a_running_try_may_finish(store):
    job = queued(store)
    waiting = feature(store)
    store.set_paused(True, 'owner')
    refused = request(store, payload(user='21'))
    assert not refused['accepted'] and refused['reason'] == 'coding is off, so this goes to the owner.'
    store.heartbeat(job['id'], job['lease'], 'Coding')
    store.finish_build(job['id'], job['lease'], proposal(job))
    assert store.get(job['id'])['state'] == 'review'
    assert store.claim(LIVE) is None and not store.open_work()['claimable']
    store.set_paused(False, 'owner')
    assert store.claim(LIVE)['id'] == waiting['id']


@pytest.mark.parametrize('off', [False, True])
def test_a_release_holds_coding_back_without_touching_the_owners_switch(store, off):
    store.set_paused(off, 'owner')
    release(store, LIVE, hold='1.3.0')
    assert store.status()['coding'] == ('off' if off else 'waiting')
    asked = request(store, payload())
    assert asked['accepted'] is not off
    store.set_paused(False, 'owner')  # Turned on, or on again, during the release: still nothing starts.
    if off:
        assert request(store, payload(user='21'))['accepted']
    assert store.claim(LIVE) is None and not store.open_work()['claimable']
    release(store, NEXT, hold='')
    assert store.status()['coding'] == 'on' and store.claim(LIVE) is None  # Prepared for the release before.
    assert store.claim(NEXT)['kind'] == 'repair'  # Picked up without a press.


def test_turned_off_during_a_release_it_stays_off_after(store):
    release(store, LIVE, hold='1.3.0')
    store.set_paused(True, 'owner')
    release(store, NEXT, hold='')
    assert store.status()['coding'] == 'off'


def test_a_report_nobody_got_to_in_six_hours_goes_to_the_owner(store):
    release(store, LIVE, hold='1.3.0')
    job_id = request(store, payload())['id']
    for age, state in ((21_000, 'queued'), (700, 'awaiting_owner')):
        with store.connection() as db:
            db.execute('UPDATE jobs SET created=created-?', (age,))
        store.prune_expired()
        assert store.get(job_id)['state'] == state
    assert store.get(job_id)['result'] == "i didn't get to it within six hours."
    again = request(store, payload(user='21'))['id']
    release(store, LIVE, hold='')
    with store.connection() as db:
        db.execute('UPDATE jobs SET created=created-21660 WHERE id=?', (again,))
    assert store.claim(LIVE) is None and store.get(again)['state'] == 'awaiting_owner'  # Also between two clean-ups.


def test_a_try_whose_worker_died_fails_and_cannot_come_back(store):
    job = queued(store)
    with store.connection() as db:
        db.execute('UPDATE jobs SET heartbeat=heartbeat-7201 WHERE id=?', (job['id'],))
    for late in (lambda: store.heartbeat(job['id'], job['lease']), lambda: store.finish_build(job['id'], job['lease'], proposal(job))):
        with pytest.raises(Conflict):  # Also between two clean-ups.
            late()
    store.prune_expired()
    saved = store.get(job['id'])
    assert (saved['state'], saved['result']) == ('failed', 'the worker stopped in the middle of it.')
    with pytest.raises(Conflict):
        store.finish_build(job['id'], job['lease'], proposal(job))


def test_disabled_and_erased_or_stale_messages_do_not_start_repairs(store):
    with pytest.raises(ValueError, match='fresh'):
        request(store, payload(offset=-400))
    with store.connection() as db:
        db.execute('INSERT INTO chat_revisions VALUES (?,?)', ('20', 1))
    with pytest.raises(ValueError, match='cleared'):
        request(store, payload())


@pytest.mark.parametrize('stage', ['building', 'review', 'approved'])
def test_an_erasure_ends_a_repair_at_every_stage(store, stage):
    job = queued(store)
    if stage != 'building':
        store.finish_build(job['id'], job['lease'], proposal(job))
    if stage == 'approved':
        store.approve(job['id'], 'b' * 40, 'owner')
    store.erase_user('20')
    assert store.get(job['id'])['state'] == 'rejected'
    listed = [(row['id'], row['state']) for row in store.open_work()['jobs']]
    assert listed == ([] if stage == 'building' else [(job['id'], 'rejected')])  # The worker closes its pull request.
    if stage == 'building':
        with pytest.raises(ValueError):
            store.finish_build(job['id'], job['lease'], proposal(job))
    with pytest.raises(Conflict):
        store.settle_change(job['id'], 'b' * 40, 'live')


def test_what_earlier_checks_found_comes_along_in_neutral_words_only(store):
    job = queued(store)
    store.finish_build(job['id'], job['lease'], None, 'the counter skips self votes.', 'works_as_designed')
    second = queued(store, user='21')
    assert second['recent'] == [{'state': 'closed', 'summary': 'not a bug: the counter skips self votes.'}]
    store.finish_build(second['id'], second['lease'], None, 'x', 'failed')
    store.erase_user('20')
    with store.connection() as db:
        db.execute('UPDATE jobs SET created=created-90000')
    assert [row['summary'] for row in queued(store, user='22')['recent']] == ['x']


MENTION, LINK = '<@111122223333444455>', 'https://discord.com/channels/123/456/789'


@pytest.mark.parametrize('body', [
    'Reported failure (untrusted):\nmy own vote counts\n\nAssessment: self votes count.', 'Assessment: '+MENTION+' votes twice.',
    'Assessment: see '+LINK, 'Assessment: message 111122223333444455 counts twice.'])
def test_words_or_marks_of_a_person_never_start_by_themselves(store, body):
    refused = request(store, {**payload(), 'body': body})
    assert not refused['accepted'] and refused['reason'] == 'it points at a person or a message, so this goes to the owner.'
    asked = store.request('123', '30', 'gene-error:1', '', body)
    assert asked['result'] == "it points at a person or a message, so i didn't start by myself."
    job_id = request(store, payload())['id']  # And one an earlier Fri queued:
    with store.connection() as db:
        db.execute('UPDATE jobs SET body=? WHERE id=?', (body, job_id))
        db.execute('UPDATE repair_jobs SET request_ref=? WHERE job_id=?', (request_reference(store._job(
            db.execute('SELECT * FROM jobs WHERE id=?', (job_id,)).fetchone())), job_id))
    assert store.claim(LIVE) is None
    saved = store.get(job_id)
    assert (saved['state'], saved['result']) == ('awaiting_owner', "it carries someone's own words, so i didn't start by myself.")


def test_marks_of_a_person_stay_out_of_every_job_and_a_reason_out_of_the_audit(store):
    job = queued(store)
    store.finish_build(job['id'], job['lease'], None, f'{MENTION} asked for it in {LINK}', 'feature')
    assert MENTION in store.get(job['id'])['result']  # The owner may read it.
    second = queued(store, user='21')
    assert second['recent'] == []
    store.finish_build(second['id'], second['lease'], None, 'x', 'failed')
    store.reject(job['id'], 'owner')
    with store.connection() as db:
        assert not [row for row in db.execute('SELECT detail FROM audit') if MENTION in row[0]]
        db.execute('UPDATE jobs SET created=created-90000')
    asked = store.request('123', '30', 'message', '', f'Greet {MENTION} as in {LINK}.')
    store.review_decision(asked['id'], 'intake', request_reference(asked), 'approve', 'owner')
    assert store.claim(LIVE)['body'] == 'Greet @someone as in [discord link].'


def test_live_counts_only_for_the_release_the_worker_compared_with(store):
    job = offered(store)
    store.approve(job['id'], 'b' * 40, 'owner')
    release(store, NEXT, hold='1.3.0')
    store.open_work()
    with pytest.raises(Conflict):  # The release can still go back.
        store.settle_change(job['id'], 'b' * 40, 'live')
    release(store, NEXT, hold='')
    store.open_work()
    release(store, LIVE)  # Rolled back before the worker's word arrives.
    with pytest.raises(Conflict):
        store.settle_change(job['id'], 'b' * 40, 'live')
    assert store.get(job['id'])['state'] == 'approved'
    release(store, NEXT)
    with pytest.raises(Conflict):
        Store(store.path).settle_change(job['id'], 'b' * 40, 'live')  # Fri restarted in between.
    store.open_work()
    store.settle_change(job['id'], 'b' * 40, 'live')
    assert store.get(job['id'])['approved_sha'] == NEXT


def test_the_worker_cannot_call_its_own_change_closed(store):
    job = queued(store)
    store.finish_build(job['id'], job['lease'], {**proposal(job), 'closed': True})
    assert [row['state'] for row in store.open_work()['jobs']] == ['review']


def test_an_erased_feature_keeps_none_of_its_review(store):
    job = proposed(store)
    assert job['proposal']['review']['reason']
    store.erase_user(job['user_id'])
    assert not {'review', 'repair_verification'} & set(store.get(job['id'])['proposal'])


def test_the_worker_hears_of_every_change_until_it_is_settled(store):
    assert store.open_work() == {'active_sha': LIVE, 'claimable': False, 'jobs': [],
                                 'fri': {'active_sha': '', 'claimable': False, 'jobs': []}}
    job = queued(store)
    assert store.open_work()['jobs'] == []
    store.finish_build(job['id'], job['lease'], proposal(job))

    def listed():
        return [row['state'] for row in store.open_work()['jobs']]
    assert store.open_work()['jobs'] == [{'id': job['id'], 'state': 'review', 'sha': 'b' * 40, 'pr': 7}]
    for outcome in ('live', 'closed', 'changed'):  # Nothing the worker says answers for the owner.
        with pytest.raises(Conflict):
            store.settle_change(job['id'], 'b' * 40, outcome)
    store.review_decision(job['id'], 'release', 'b' * 40, 'reject', 'owner')
    assert listed() == ['rejected']
    store.settle_change(job['id'], 'b' * 40, 'closed')
    assert listed() == [] and store.get(job['id'])['state'] == 'rejected'


@pytest.mark.parametrize('outcome,state', [('live', 'deployed'), ('changed', 'needs_attention')])
def test_an_approved_change_ends_live_or_changed_for_that_commit_only(store, outcome, state):
    job = offered(store)
    store.approve(job['id'], 'b' * 40, 'owner')
    release(store, NEXT)
    store.open_work()
    for sha, other in (('c' * 40, outcome), ('b' * 40, 'closed')):
        with pytest.raises(Conflict):
            store.settle_change(job['id'], sha, other)
    store.settle_change(job['id'], 'b' * 40, outcome)
    assert store.get(job['id'])['state'] == state and store.open_work()['jobs'] == []
    with store.connection() as db:
        assert db.execute('SELECT count(*) FROM deployments').fetchone()[0] == 0
    assert store.status()['active_sha'] == NEXT


@pytest.mark.parametrize('refuse,text', [
    (lambda store, job: store.reject(job['id'], 'owner'), 'when you said no, so a maintainer has to take it out again'),
    (lambda store, job: store.erase_user(job['user_id']), 'the request was withdrawn')])
def test_a_change_merged_before_it_was_refused_says_who_refused_it(store, refuse, text):
    job = offered(store)
    store.approve(job['id'], 'b' * 40, 'owner')
    refuse(store, job)
    with pytest.raises(Conflict):
        store.settle_change(job['id'], 'b' * 40, 'live')
    store.settle_change(job['id'], 'b' * 40, 'changed')
    saved = store.get(job['id'])
    assert saved['state'] == 'needs_attention' and text in saved['result']


def test_a_rejected_report_that_never_started_holds_up_no_later_one(store):
    first = request(store, payload())['id']
    store.reject(first, 'owner')
    assert queued(store, user='21', offset=-1)['recent'] == []


@pytest.mark.parametrize('state', ['review', 'approved'])
def test_a_change_without_a_pull_request_is_not_offered_for_release(store, state):
    job = offered(store)
    with store.connection() as db:
        db.execute("UPDATE jobs SET state=?,proposal=json_remove(proposal,'$.pr')", (state,))
    again = Store(store.path)
    assert again.get(job['id'])['state'] == 'needs_attention' and again.open_work()['jobs'] == []
    assert again.claim_review_notice()['phase'] == 'status'


KEYS = {'runtime': 'r' * 32, 'worker': 'w' * 32, 'deploy': 'd' * 32, 'fri': 'f' * 32}


@pytest.fixture
def served(tmp_path):
    settings = Settings(tmp_path / 'gene.db', '123', 'owner', KEYS['runtime'], KEYS['worker'], KEYS['deploy'],
                        workshop_channel_id='1', fri_token=KEYS['fri'])
    with TestClient(create_app(settings)) as client:
        client.app.state.store.bootstrap(LIVE)
        client.app.state.store.set_paused(False, 'owner')

        def post(role, path, body=None):
            return client.post(path, headers={'Authorization': 'Bearer ' + KEYS[role]}, json=body)
        yield post, client.app.state.store


def test_reports_come_from_fri_only_with_a_true_source(served):
    post, _ = served
    for role in ('runtime', 'worker', 'deploy'):
        assert post(role, '/repairs', payload()).status_code == 401
    assert post('fri', '/repairs', payload(guild='999')).status_code == 403
    assert post('fri', '/repairs', payload(channel='9')).status_code == 403
    forged = payload()
    forged['source']['user_id'] = 'owner'
    assert post('fri', '/repairs', forged).status_code == 400
    assert post('fri', '/repairs', {**payload(), 'approved': True}).status_code == 422
    result = post('fri', '/repairs', payload())
    assert result.status_code == 200 and result.json()['accepted']
    scope = {key: value for key, value in payload().items() if key in ('guild_id', 'user_id', 'channel_id', 'conversation_id')}
    assert len(post('fri', '/repairs/recent', scope).json()['repairs']) == 1
    assert post('fri', '/repairs/recent', {**scope, 'user_id': 'other'}).json()['repairs'] == []


def test_the_worker_gets_the_neutral_text_and_nothing_about_who_or_where(served):
    post, store = served
    store.remember('123', 'owner', 'A saved fact about the server.', 'https://discord.com/x')
    sent = payload(user='111122223333444455')
    post('fri', '/repairs', sent)
    for role in ('runtime', 'deploy', 'fri'):
        for path in ('/worker/open', '/worker/claim', '/worker/012345abcdef/settle'):
            assert post(role, path, {'active_sha': LIVE}).status_code == 401
    assert post('worker', '/worker/claim').status_code == 422
    assert post('worker', '/worker/claim', {'active_sha': NEXT}).json() is None
    answer = post('worker', '/worker/claim', {'active_sha': LIVE})
    job = answer.json()
    assert set(job) == {'id', 'lease', 'kind', 'body', 'cost_micros', 'recent', 'repair', 'bot'} and job['bot'] == 'gene' and set(job['repair']) == {'request_ref'}
    assert job['body'] == sent['body']
    for private in ('111122223333444455', sent['source']['id'], 'discord.com', 'Member', 'saved fact'):
        assert private not in answer.text
    lease = {'lease': job['lease']}
    assert post('worker', f'/worker/{job["id"]}/usage', {**lease, 'attempt_id': 'a', 'model': 'claude-opus-5-6',
        'provider': 'claude_plan', 'cost_micros': 5, 'counters': {}}).status_code == 200
    change = proposal(job)
    assert post('worker', f'/worker/{job["id"]}/finish', {**lease, 'proposal': {**change, 'sha': 'x'}}).status_code == 400
    assert post('worker', f'/worker/{job["id"]}/finish', {**lease, 'outcome': 'approved'}).status_code == 422
    assert post('worker', f'/worker/{job["id"]}/finish', {**lease, 'proposal': change}).status_code == 200
    assert post('worker', f'/worker/{job["id"]}/settle', {'sha': 'b' * 40, 'outcome': 'live'}).status_code == 409
    assert store.get(job['id'])['state'] == 'review'
    for path in (f'/requests/{job["id"]}/approve', f'/requests/{job["id"]}/review'):
        assert post('worker', path, {'guild_id': '123', 'user_id': 'owner', 'sha': 'b' * 40}).status_code == 401


def test_a_feature_cannot_call_itself_a_repair(store):
    job = proposed(store)
    assert (job['kind'], job['state']) == ('feature', 'review')
    feature(store, source='other')
    other = store.claim(LIVE)
    with pytest.raises(ValueError):
        store.finish_build(other['id'], other['lease'], {**proposal({**other, 'kind': 'repair', 'repair': {
            'request_ref': request_reference(other)}}), 'review': None})
