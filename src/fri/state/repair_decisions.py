"""Fri's own yes to one proven repair (since 2026-12-31), and what the installer made of it.

The installer is a program on the host. It writes `refused`, `live` and `taken_back` here and never touches
a job: `settle` moves the job after it. Without one, no row is ever written and the owner is asked as before."""

import contextlib
import os
import stat
import time

from .fri_reply_checks import neutral
from .privacy import clean
from .repair_policy import ACTOR, FRI_JOBS, checked
from .repair_store import about, record

HOLD = 3600  # The owner's question waits this long for Fri's answer,
DAY = 86400  # and this long for the installer. It starts no switch on a yes older than 23 hours.
SEEN = 15*60  # The installer leaves its mark every five minutes.
UNSURE, CHANGED = "i wasn't sure about it.", 'something changed while i was checking it.'


def initialize(db):
    db.executescript('''
        CREATE TABLE IF NOT EXISTS repair_decisions (
            job_id TEXT PRIMARY KEY REFERENCES jobs(id), sha TEXT, base_sha TEXT, state TEXT, reason TEXT,
            wrong TEXT, works TEXT, at REAL, restart_s INTEGER
        );
        -- A trigger, so it also holds for an older controller's erasure.
        CREATE TRIGGER IF NOT EXISTS repair_decisions_erased AFTER UPDATE OF source_id ON jobs
        WHEN NEW.source_id LIKE 'erased:%' BEGIN
            UPDATE repair_decisions SET reason='',wrong='',works='' WHERE job_id=NEW.id;
        END;
    ''')


def found(db, job_id):
    """None for a fix of Fri's own code: whatever a row says, that is the owner's alone."""
    row = db.execute(f'SELECT * FROM repair_decisions WHERE job_id=? AND job_id NOT IN {FRI_JOBS}', (job_id,)).fetchone()
    return dict(row) if row else None


def live(db, job):
    """The decision of a repair that went live by Fri's own yes, once its job was moved."""
    fix = found(db, job['id'])
    return fix if fix and fix['state'] == 'live' and job['approved_sha'] else None


def shown(db, item):
    """A job as Fri's model and people read it: `approved` would call a live fix one that still waits."""
    fix = found(db, item['id'])
    if fix and fix['state'] == 'live' and item['state'] in ('approved', 'deployed', 'needs_attention'):
        item.update(state='deployed', result=f"fri put it live after its own check. {item.get('result') or ''}".strip())
    elif fix and fix['state'] == 'taken_back' and item['state'] == 'rejected':
        item['result'] = "fri put it live after its own check, but gene didn't take it well, so it was taken back."
    return item


def fits(store, db, job, sha):
    """Everything a yes to exactly this commit rests on, as it is now. `owner_only` marks a repair that only passes a
    wider rule than an ordinary one (since 2026-12-31): never Fri's to decide."""
    change = job['proposal'] or {}
    return (job['kind'] == 'repair' and job['state'] == 'review' and change.get('sha') == sha and
            not change.get('owner_only') and about(db, job['id']) == 'gene' and
            change.get('base_sha') == store._setting(db, 'active_sha') and store.coding(db) == 'on' and
            checked(job, record(db, job['id']), change))


def start(store, db, job):
    """Hold the owner's question back while Fri reads the change, if an installer is there to act on a yes."""
    with contextlib.suppress(OSError):
        mark = os.lstat(store.path.parent/'fix-installer.seen')
        if (stat.S_ISREG(mark.st_mode) and abs(time.time()-mark.st_mtime) <= SEEN and
                fits(store, db, job, job['proposal']['sha'])):
            db.execute('INSERT INTO repair_decisions(job_id,sha,base_sha,state,at) VALUES (?,?,?,"deciding",?)',
                       (job['id'], job['proposal']['sha'], job['proposal']['base_sha'], time.time()))


def knock(store):
    """Tell the installer to look. The file carries no authority, and a missed one is made again by `settle`."""
    with contextlib.suppress(OSError):
        os.close(os.open(store.path.parent/'fix-request', os.O_CREAT | os.O_WRONLY | os.O_NOFOLLOW, 0o600))


def settle(store, db):
    """Move each job once to where its decision leads. Nothing is asked or approved here."""
    now = time.time()
    for state, limit, why in (('deciding', HOLD, "i didn't get to it within an hour."),
                              ('yes', DAY, "it couldn't go live within a day.")):
        db.execute('UPDATE repair_decisions SET state="no",reason=? WHERE state=? AND at<?', (why, state, now-limit))
    rows = db.execute('SELECT d.job_id,d.sha,d.state,j.state AS job,j.approved_by FROM repair_decisions d '
                      'JOIN jobs j ON j.id=d.job_id WHERE j.state IN ("review","approved","rejected") '
                      f'AND j.id NOT IN {FRI_JOBS}').fetchall()
    for row in rows:
        if row['state'] == 'yes' and row['job'] == 'review':
            knock(store)
        elif row['state'] == 'live' and row['approved_by'] != ACTOR:  # Whatever Fri's side did meanwhile: Gene runs it.
            db.execute('UPDATE jobs SET state="approved",approved_by=?,approved_sha=?,updated=?,'
                       "proposal=json_remove(proposal,'$.closed') WHERE id=?", (ACTOR, row['sha'], now, row['job_id']))
            store._audit(db, ACTOR, 'approve', row['job_id'], row['sha'])
        elif row['state'] == 'taken_back' and row['job'] != 'rejected':
            db.execute('UPDATE jobs SET state="rejected",updated=? WHERE id=?', (now, row['job_id']))
            store._audit(db, ACTOR, 'reject', row['job_id'], row['sha'])


def undecided(store):
    """The one repair Fri has to decide now. One that no longer qualifies goes to the owner."""
    with store.connection() as db:
        db.execute('BEGIN IMMEDIATE')
        settle(store, db)
        for row in db.execute('SELECT * FROM repair_decisions WHERE state="deciding" ORDER BY at').fetchall():
            job = store._job(db.execute('SELECT * FROM jobs WHERE id=?', (row['job_id'],)).fetchone())
            if fits(store, db, job, row['sha']):
                evidence = job['proposal']['repair_verification']
                return {'id': job['id'], 'sha': row['sha'], 'base_sha': row['base_sha'], 'assessment': job['body'],
                        'test': evidence['regression_path'],
                        'checkers': [evidence[key]['reason'] for key in ('verification', 'review')]}
            db.execute('UPDATE repair_decisions SET state="no",reason=? WHERE job_id=?', (CHANGED, row['job_id']))


def decide(store, job_id, sha, yes, reason, wrong, works):
    def said(text, limit):  # Nothing that points at a person or a message, and never half a sentence.
        text = ' '.join(clean(text).split())
        return text if len(text) <= limit and '@' not in text and neutral(text, None) == text else ''
    with store.connection() as db:
        db.execute('BEGIN IMMEDIATE')
        settle(store, db)
        row = found(db, job_id)
        if not row or row['sha'] != sha:
            raise ValueError('That change is not waiting for an answer')
        if row['state'] != 'deciding':
            return row['state']  # Answered before, or too late.
        job = store._job(db.execute('SELECT * FROM jobs WHERE id=?', (job_id,)).fetchone())
        fit = fits(store, db, job, sha)  # If not, the report may be erased: then none of the model's words stay.
        state, reason = 'yes' if yes and fit else 'no', said(reason, 300) or UNSURE if fit else CHANGED
        wrong, works = (said(wrong, 300), said(works, 60)) if state == 'yes' else ('', '')
        db.execute('UPDATE repair_decisions SET state=?,reason=?,wrong=?,works=?,at=? WHERE job_id=?',
                   (state, reason, wrong, works, time.time(), job_id))
        store._audit(db, ACTOR, 'repair_'+state, job_id, sha)
    if state == 'yes':
        knock(store)
    return state
