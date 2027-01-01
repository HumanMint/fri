"""Jobs about Fri's own code: the worker interface keeps them apart from Gene's, and only the owner ever decides one."""

import json
import time

import pytest
from fastapi.testclient import TestClient

from fri.fri_reviews import review_message
from fri.state.api import create_app
from fri.state.config import Settings
from fri.state.repair_decisions import decide, fits, settle, undecided
from fri.state.repair_policy import FRI_POLICY, POLICY
from fri.state.repair_store import own, request
from fri.state.requester_notices import claim as claim_reply
from fri.state.reviews import request_reference
from fri.state.store import Conflict, Store
from state.conftest import LIVE, proposal
from state.conftest import request as feature
from state.test_repairs import payload

MINE, NEWER = 'e' * 40, 'f' * 40
FAULT = {'guild_id': '123', 'user_id': '77', 'type': 'KeyError', 'file': 'fri_times.py', 'function': 'render', 'count': 3}


def live(store, sha=MINE):
    """What the release script writes: it makes the setting when Fri first has one."""
    with store.connection() as db:
        db.execute("INSERT INTO settings VALUES ('fri_active_sha', ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", (sha,))


@pytest.fixture
def fri(store):
    live(store)
    (store.path.parent/'fix-installer.seen').touch()  # An installer runs: a Gene fix would be Fri's to decide.
    return store


def reported(store, **where):
    answer = request(store, {**payload(**where), 'bot': 'fri'})
    assert answer['accepted'], answer
    return answer['id']


def claimed(store):
    job_id = reported(store)
    job = store.claim(MINE, 'fri')
    assert (job['id'], job['bot'], job['repair']['base_sha'], job['repair']['policy']) == (job_id, 'fri', MINE, FRI_POLICY)
    return job


def change(job, **extra):
    return {**proposal(job, base=MINE, bot='fri'), **extra}


def offered(store, **extra):
    job = claimed(store)
    store.finish_build(job['id'], job['lease'], change(job, **extra))
    return store.get(job['id'])


def rows(store, table='repair_decisions'):
    with store.connection() as db:
        return [dict(row) for row in db.execute(f'SELECT * FROM {table}')]


def words(notice):
    embed, attachment, view = review_message(notice)
    text = json.dumps(embed.to_dict(), ensure_ascii=False)
    return text + (attachment.fp.read().decode() if attachment else '')


def told(store):
    notice = store.claim_review_notice()
    store.finish_review_notice(notice['job']['id'], notice['lease'], '1', '2')
    return words(notice)


@pytest.fixture
def served(tmp_path):
    tokens = {role: role+'-'+'x'*32 for role in ('runtime', 'worker', 'deploy', 'fri')}
    client = TestClient(create_app(Settings(tmp_path/'api.sqlite3', '123', 'owner', tokens['runtime'], tokens['worker'],
                                            tokens['deploy'], workshop_channel_id='1', fri_token=tokens['fri'])))
    store = client.app.state.store
    store.bootstrap(LIVE)
    store.set_paused(False, 'owner')
    live(store)

    def post(role, path, body=None):
        return client.post(path, headers={'Authorization': 'Bearer '+tokens[role]}, json=body)
    return post, store


def test_an_older_worker_sees_and_gets_no_fri_job(served):
    post, store = served
    mine = reported(store)
    seen = post('worker', '/worker/open').json()
    assert {key: seen[key] for key in ('active_sha', 'claimable', 'jobs')} == {'active_sha': LIVE, 'claimable': False, 'jobs': []}
    assert seen['fri'] == {'active_sha': MINE, 'claimable': True, 'jobs': []}
    for sha in (LIVE, MINE):
        assert post('worker', '/worker/claim', {'active_sha': sha}).json() is None
    assert post('worker', '/worker/claim', {'active_sha': LIVE, 'bot': 'fri'}).json() is None  # Fri's own version counts.
    assert post('worker', '/worker/claim', {'active_sha': MINE, 'bot': 'both'}).status_code == 422
    job = post('worker', '/worker/claim', {'active_sha': MINE, 'bot': 'fri'}).json()
    assert (job['id'], job['bot']) == (mine, 'fri') and set(job['repair']) == {'request_ref'}
    sent = {'lease': job['lease'], 'proposal': change(job, small=True, texts=[{'old': 'a', 'new': 'b'}])}
    assert post('worker', f'/worker/{mine}/finish', sent).status_code == 200
    seen = post('worker', '/worker/open').json()
    assert seen['jobs'] == [] and seen['fri']['jobs'] == [{'id': mine, 'state': 'review', 'sha': 'b'*40, 'pr': 7}]


def test_a_waiting_job_of_one_bot_never_blocks_or_answers_for_the_other(fri):
    mine, genes = reported(fri), request(fri, payload(user='21'))['id']
    assert fri.claim(MINE) is None and fri.claim(LIVE)['id'] == genes
    assert not fri.open_work()['fri']['claimable']  # One try at a time, whichever bot it is for.
    with pytest.raises(Conflict):
        fri.finish_build(mine, 'x', None)


def test_what_one_bots_checks_found_stays_out_of_the_others_job(fri):
    job = claimed(fri)
    fri.finish_build(job['id'], job['lease'], None, 'the clock was read twice.', 'needs_attention')
    assert request(fri, payload(user='21'))['accepted']
    assert fri.claim(LIVE)['recent'] == []


def test_both_bots_share_two_tries_a_day(fri):
    sent = payload()
    assert request(fri, sent)['accepted'] and request(fri, {**sent, 'bot': 'fri'})['accepted']  # One message, both bots.
    assert request(fri, {**sent, 'bot': 'fri'})['duplicate']
    assert not request(fri, payload(user='22'))['accepted'] and not own(fri, FAULT)['accepted']
    assert len(rows(fri, 'jobs')) == 2


def test_without_a_live_version_of_fri_nothing_starts(store):
    assert not request(store, {**payload(), 'bot': 'fri'})['accepted'] and not own(store, FAULT)['accepted']
    assert store.open_work()['fri'] == {'active_sha': '', 'claimable': False, 'jobs': []}


@pytest.mark.parametrize('bad', [
    {'url': 'https://github.com/HumanMint/gene/pull/7'}, {'url': 'https://github.com/HumanMint/fri/pull/8'},
    {'small': 'yes'}, {'small': 1}, {'small': None}, {'texts': 'x'}, {'texts': None}, {'texts': [{'old': 'a'}]},
    {'texts': [{'old': 'a', 'new': 3}]}, {'texts': [{'old': 'a', 'new': 'b', 'more': 'c'}]},
    {'texts': [{'old': 'a'*401, 'new': 'b'}]}, {'texts': [{'old': 'a', 'new': 'b'}]*6}])
def test_a_fri_change_needs_its_own_repository_and_well_shaped_notes(fri, bad):
    job = claimed(fri)
    with pytest.raises(ValueError):
        fri.finish_build(job['id'], job['lease'], change(job, **bad))
    assert fri.get(job['id'])['state'] == 'building'


def test_evidence_must_name_the_jobs_own_policy(fri):
    job = claimed(fri)
    forged = change(job)
    forged['repair_verification']['policy'] = POLICY
    with pytest.raises(ValueError, match='evidence'):
        fri.finish_build(job['id'], job['lease'], forged)
    fri.finish_build(job['id'], job['lease'], None, 'x', 'failed')
    assert request(fri, payload(user='21'))['accepted']
    genes = fri.claim(LIVE)
    for bot in ('fri', 'gene'):
        forged = proposal(genes, bot=bot)
        forged['repair_verification']['policy'] = FRI_POLICY
        with pytest.raises(ValueError):
            fri.finish_build(genes['id'], genes['lease'], forged)


@pytest.mark.parametrize('notes', [{}, {'small': True}, {'small': True, 'owner_only': False}])
def test_fri_never_decides_on_its_own_fix(fri, notes):
    job = offered(fri, **notes)
    assert job['state'] == 'review' and rows(fri) == [] and undecided(fri) is None
    with fri.connection() as db:
        assert not fits(fri, db, job, 'b'*40)
    with pytest.raises(ValueError):
        decide(fri, job['id'], 'b'*40, True, '', '', '')
    notice = fri.claim_review_notice()
    assert (notice['phase'], notice['bot']) == ('release', 'fri') and 'fix' not in notice
    assert notice['job']['proposal'].get('small') is notes.get('small')  # Recorded, and nothing more.


@pytest.mark.parametrize('state', ['deciding', 'yes', 'live', 'taken_back', 'refused', 'no'])
def test_a_forged_decision_gets_nowhere(fri, state):
    job = offered(fri, small=True)
    with fri.connection() as db:
        db.execute('INSERT INTO repair_decisions(job_id,sha,base_sha,state,at,reason,wrong,works) VALUES (?,?,?,?,?,"","","")',
                   (job['id'], 'b'*40, MINE, state, time.time()))
        settle(fri, db)
    assert undecided(fri) is None
    saved = fri.get(job['id'])
    assert (saved['state'], saved['approved_by'], saved['approved_sha']) == ('review', None, None)
    assert not (fri.path.parent/'fix-request').exists()
    notice = fri.claim_review_notice()
    assert notice['phase'] == 'release' and 'fix' not in notice
    fri.erase_user('20')
    assert fri.get(job['id'])['state'] == 'rejected'  # Nor does it keep a withdrawn report's fix alive.


@pytest.mark.parametrize('how', ['late', 'feature', 'changed', 'words'])
def test_what_would_be_handed_to_gene_ends_with_its_reason(fri, how):
    job_id = reported(fri)
    with fri.connection() as db:
        if how == 'late':
            db.execute('UPDATE jobs SET created=created-7*3600 WHERE id=?', (job_id,))
        if how == 'changed':
            db.execute('UPDATE jobs SET body="Assessment: something else." WHERE id=?', (job_id,))
        if how == 'words':
            db.execute('UPDATE jobs SET body="what they said" WHERE id=?', (job_id,))
            job = dict(db.execute('SELECT * FROM jobs WHERE id=?', (job_id,)).fetchone())
            db.execute('UPDATE repair_jobs SET request_ref=? WHERE job_id=?', (request_reference(job), job_id))
    job = fri.claim(MINE, 'fri')
    if how == 'feature':
        fri.finish_build(job_id, job['lease'], None, 'nothing like it exists.', 'feature')
        fri.finish_build(job_id, job['lease'], None, 'nothing like it exists.', 'feature')  # Its answer was lost.
    else:
        assert job is None
    saved = fri.get(job_id)
    assert (saved['state'], saved['kind']) == ('needs_attention', 'repair') and saved['result']
    notice = fri.claim_review_notice()
    assert notice['phase'] == 'status' and 'Gene' not in words(notice) and 'gene' not in words(notice)
    assert fri.claim(MINE, 'fri') is None and fri.claim(LIVE) is None and not fri.open_work()['claimable']


def test_the_owner_hears_the_whole_way_without_a_word_about_gene(fri):
    job = offered(fri)
    said = [told(fri)]
    fri.review_decision(job['id'], 'release', 'b'*40, 'approve', 'owner')
    said.append(told(fri))
    for stale in (None, LIVE):  # Compared with another version, or with Gene's.
        fri.compared = stale and {'gene': stale, 'fri': stale}
        with pytest.raises(Conflict):
            fri.settle_change(job['id'], 'b'*40, 'live')
    live(fri, NEWER)
    with pytest.raises(Conflict):
        fri.settle_change(job['id'], 'b'*40, 'live')
    fri.open_work()
    fri.settle_change(job['id'], 'b'*40, 'live')
    saved = fri.get(job['id'])
    assert (saved['state'], saved['approved_sha']) == ('deployed', NEWER) and fri.status()['active_sha'] == LIVE
    said.append(told(fri))
    assert claim_reply(fri, job['id'], 'owner')['job']['user_id'] == '20'
    assert all('gene' not in text.lower() for text in said), said


@pytest.mark.parametrize('said_no', [False, True])
def test_a_fix_that_no_longer_fits_is_told_as_fris_own(fri, said_no):
    job = offered(fri)
    fri.review_decision(job['id'], 'release', 'b'*40, 'reject' if said_no else 'approve', 'owner')
    fri.settle_change(job['id'], 'b'*40, 'changed')
    assert fri.get(job['id'])['result'] == (
        'it was already in me when you said no, so a maintainer has to take it out again.' if said_no else
        'i changed in the meantime, so this fix no longer fits.')
    assert 'gene' not in words(fri.claim_review_notice()).lower()


def test_two_changes_with_one_number_stay_two(fri):
    mine = offered(fri)
    assert request(fri, payload(user='21'))['accepted']
    job = fri.claim(LIVE)
    fri.finish_build(job['id'], job['lease'], proposal(job, 'c'*40, pr=7))
    work = fri.open_work()
    assert [row['id'] for row in work['jobs']] == [job['id']] and [row['id'] for row in work['fri']['jobs']] == [mine['id']]


def test_an_own_error_makes_one_job_per_live_version_also_after_a_restart(fri):
    first = own(fri, FAULT)
    assert first['accepted'] and not first['duplicate']
    again = own(Store(fri.path), {**FAULT, 'count': 9})
    assert (again['id'], again['duplicate']) == (first['id'], True) and len(rows(fri, 'jobs')) == 1
    job = fri.claim(MINE, 'fri')
    assert job['body'] == (
        "Assessment: KeyError came up 3 times within a day in render of src/fri/fri_times.py, Fri's own code (garbled: a model "
        'reply it could not read).\n\nProposed repair: find out why and fix it there.')
    fri.finish_build(job['id'], job['lease'], change(job))
    text = words(fri.claim_review_notice())
    assert 'Fri · noticed it myself' in text and 'Reported by: Fri (noticed it myself)' in text and '<@' not in text
    live(fri, NEWER)
    assert not own(fri, FAULT)['accepted']  # One a day.
    aged(fri)
    assert own(fri, FAULT)['id'] != first['id']


def aged(store):
    with store.connection() as db:
        db.execute('UPDATE jobs SET created=created-86401')


OTHER = {**FAULT, 'function': 'said_at'}


@pytest.mark.parametrize('since', ['queued', 'finished', 'erased'])
def test_own_errors_take_one_try_a_day_and_leave_a_member_the_other(fri, since):
    first = own(fri, FAULT)['id']
    if since == 'finished':
        fri.finish_build(first, fri.claim(MINE, 'fri')['lease'], None, 'could not show it.', 'needs_attention')
    if since == 'erased':
        fri.erase_user(FAULT['user_id'])
        assert fri.get(first)['source_id'].startswith('erased:')
    assert not own(fri, OTHER)['accepted'] and len(rows(fri, 'jobs')) == 1
    assert request(fri, payload())['accepted'] and not request(fri, payload(user='21'))['accepted']
    aged(fri)
    assert own(fri, OTHER)['accepted']  # Asked again later.


def test_an_own_error_gets_in_after_one_member_report_and_not_after_two(fri):
    assert request(fri, payload())['accepted'] and own(fri, FAULT)['accepted']
    aged(fri)
    assert request(fri, payload(user='21'))['accepted'] and request(fri, payload(user='22'))['accepted']
    assert not own(fri, OTHER)['accepted']


@pytest.mark.parametrize('name', ['render', '<lambda>', '<listcomp>', '__init__'])
def test_every_name_python_gives_passes_the_body_check(fri, name):
    assert own(fri, {**FAULT, 'function': name})['accepted']


def test_an_own_error_waits_while_coding_is_off(fri):
    fri.set_paused(True, 'owner')
    assert not own(fri, FAULT)['accepted'] and rows(fri, 'jobs') == []


@pytest.mark.parametrize('file', [
    'state/repair_store.py', 'state/repair_api.py', 'state/privacy.py', 'fri_fix_judge.py', 'fri_fixes.py', 'fri_fixes_own.py',
    'fri_reviews.py', 'fri_usage.py', 'fri_provider.py', 'subscription.py', 'jpcall/twilio.py'])
def test_a_closed_file_files_no_job(fri, file):
    assert own(fri, {**FAULT, 'file': file}) == {'accepted': False, 'closed': True, 'live': MINE}
    assert rows(fri, 'jobs') == [] and rows(fri, 'repair_jobs') == []


def test_the_own_error_route_is_fris_alone_and_takes_names_only(served):
    post, store = served
    fault = {key: value for key, value in FAULT.items() if key != 'guild_id'}
    for role in ('runtime', 'worker', 'deploy'):
        assert post(role, '/repairs/own', fault).status_code == 401
    for bad in ({'type': 'KeyError: ada said hi'}, {'file': '../x.py'}, {'file': 'state/../x.py'}, {'function': 'a b'}, {'count': 2}):
        assert post('fri', '/repairs/own', {**fault, **bad}).status_code == 422
    assert post('fri', '/repairs/own', fault).json()['accepted']
    assert store.get(rows(store, 'jobs')[0]['id'])['guild_id'] == '123'


def test_earlier_repairs_are_listed_for_the_bot_asked_about(served):
    post, store = served
    mine, genes = reported(store), request(store, payload())['id']
    scope = {key: payload()[key] for key in ('guild_id', 'user_id', 'channel_id', 'conversation_id')}
    for extra, job_id in (({}, genes), ({'bot': 'gene'}, genes), ({'bot': 'fri'}, mine)):
        assert [row['id'] for row in post('fri', '/repairs/recent', {**scope, **extra}).json()['repairs']] == [job_id]


def test_an_erased_report_takes_fris_changed_words_with_it(fri):
    job = offered(fri, texts=[{'old': 'hello', 'new': 'hi'}])
    fri.erase_user('20')
    saved = fri.get(job['id'])
    assert saved['state'] == 'rejected' and 'texts' not in saved['proposal']


def test_the_fri_before_this_one_refuses_such_a_job(fri):
    """Its two checks at 618e6a4d, as written there: both compare with Gene's policy alone."""
    job = offered(fri)
    with fri.connection() as db:
        saved = dict(db.execute('SELECT * FROM repair_jobs WHERE job_id=?', (job['id'],)).fetchone())
    older = 'existing-features-v1'
    assert POLICY == older
    assert not bool(saved and saved['policy'] == older and saved['request_ref'] == request_reference(job))  # eligible
    assert not (saved['policy'] == older and job['proposal']['repair_verification']['policy'] == older)  # checked


def test_a_job_an_older_fri_made_a_feature_is_not_built_on_either_bot(fri):
    job_id = reported(fri)
    with fri.connection() as db:
        db.execute('UPDATE jobs SET kind="feature",intake_approved_by="owner",intake_approved_ref=? WHERE id=?',
                   (request_reference(fri.get(job_id)), job_id))
    assert fri.claim(LIVE) is None and fri.claim(MINE, 'fri') is None
    assert fri.get(job_id)['state'] == 'needs_attention'


def test_a_gene_feature_is_handed_out_as_before(fri):
    job = feature(fri)
    assert fri.claim(MINE, 'fri') is None and fri.claim(LIVE)['id'] == job['id']
