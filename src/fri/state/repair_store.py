"""Authenticated repair intake; member/model claims never become owner approvals."""

import time
import uuid

from .fri_context import ChatSource
from .fri_reply_checks import neutral
from .privacy import clean
from .repair_policy import ACTOR, POLICY
from .reviews import request_reference

WAIT = 6 * 3600  # A report nobody got to by then goes to the owner.
DAILY = 2


def initialize(db):
    db.executescript('''
        CREATE TABLE IF NOT EXISTS repair_jobs (
            job_id TEXT PRIMARY KEY REFERENCES jobs(id), base_sha TEXT NOT NULL,
            policy TEXT NOT NULL, request_ref TEXT NOT NULL
        );
    ''')


def record(db, job_id):
    row = db.execute('SELECT * FROM repair_jobs WHERE job_id=?', (job_id,)).fetchone()
    return dict(row) if row else None


def used_up(db):
    """Whether today's automatic checks have all been started."""
    return db.execute('SELECT count(*) FROM repair_jobs r JOIN jobs j ON r.job_id=j.id WHERE j.created>?',
                      (time.time()-86400,)).fetchone()[0] >= DAILY


def names_nobody(text):
    """Fri's own assessment, pointing at nobody: an earlier Fri queued the member's words. A plain name can't be told
    apart here; the diagnosis is told to leave names out, and Gene's checker refuses a change that carries one."""
    return text.startswith('Assessment: ') and neutral(text, None) == text


def why_asked(store, db, source_id, body):
    """Why the owner is asked about a fault Fri noticed itself."""
    if not source_id.startswith('gene-error:') or store.coding(db) not in ('on', 'waiting'):
        return ''
    if not names_nobody(body):
        return "it points at a person or a message, so i didn't start by myself."
    return 'two checks already ran today, so this one needs your yes.' if used_up(db) else ''


def eligible(db, job):
    saved = record(db, job['id'])
    return bool(saved and saved['policy'] == POLICY and saved['request_ref'] == request_reference(job))


def escalate(store, db, job_id, reason):
    db.execute('UPDATE jobs SET kind="feature",state="awaiting_owner",approved_by=NULL,approved_sha=NULL,'
               'intake_approved_by=NULL,intake_approved_ref=NULL,result=?,updated=? WHERE id=?',
               (clean(reason, 2000), time.time(), job_id))
    store._audit(db, ACTOR, 'repair_needs_owner', job_id)  # Without the reason: an erasure doesn't reach the audit.


def request(store, body):
    source = ChatSource.model_validate(body['source']).check(
        body['guild_id'], body['conversation_id'], body['user_id'])
    if source.kind != 'discord_message' or not -5 <= time.time()-source.timestamp().timestamp() <= 300:
        raise ValueError('Repair checks need a fresh Discord message')
    text = clean(body['body'], 5500)
    with store.connection() as db:
        db.execute('BEGIN IMMEDIATE')
        if body['revision'] != store._privacy_state(db, body['user_id'])[0]:
            raise ValueError('Conversation was cleared before repair verification')
        if store.coding(db) not in ('on', 'waiting'):  # Waiting for a release: it starts by itself after that.
            return {'accepted': False, 'reason': 'coding is off, so this goes to the owner.'}
        if not names_nobody(text):
            return {'accepted': False, 'reason': 'it points at a person or a message, so this goes to the owner.'}
        base = store._setting(db, 'active_sha')
        if not base:
            return {'accepted': False, 'reason': 'No live release is available to verify.'}
        # A retry of the same Discord event is idempotent. Another report is not
        # evidence of the same fault, even when it concerns the same live release.
        existing = db.execute('SELECT j.id,j.state FROM jobs j JOIN repair_jobs r ON j.id=r.job_id '
            'WHERE j.source_id=? AND j.guild_id=? AND j.user_id=? AND j.source_url=?',
            ('repair:'+source.id, body['guild_id'], body['user_id'], source.evidence()['url'])).fetchone()
        if existing:
            return {'accepted': True, 'id': existing['id'], 'state': existing['state'], 'duplicate': True}
        if used_up(db):
            return {'accepted': False, 'reason': 'two checks already ran today, so this goes to the owner.'}
        job_id, now = uuid.uuid4().hex[:12], time.time()
        db.execute('INSERT INTO jobs(id,guild_id,user_id,source_id,source_url,body,created,updated,state,kind) '
            'VALUES (?,?,?,?,?,?,?,?,"queued","repair")', (job_id, body['guild_id'], body['user_id'],
            'repair:'+source.id, source.evidence()['url'], text, now, now))
        job = dict(db.execute('SELECT * FROM jobs WHERE id=?', (job_id,)).fetchone())
        db.execute('INSERT INTO repair_jobs VALUES (?,?,?,?)', (job_id, base, POLICY, request_reference(job)))
        store._audit(db, ACTOR, 'repair_verification_queued', job_id, 'Verify an existing fault before editing feature code.')
        return {'accepted': True, 'id': job_id, 'state': 'queued', 'duplicate': False}
