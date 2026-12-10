"""Whether the controller knows which Gene release is running."""

import json
import time

from .store import Store

KEY = 'runtime_unknown'


def initialize(db):
    db.execute("INSERT OR IGNORE INTO settings VALUES (?, '')", (KEY,))


def current(db):
    row = db.execute('SELECT value FROM settings WHERE key=?', (KEY,)).fetchone()
    return json.loads(row[0]) if row and row[0] else None


def mark(db, job, proposal):
    db.execute('UPDATE settings SET value=? WHERE key=?', (json.dumps({
        'job_id': job['id'], 'kind': job['kind'], 'sha': proposal['sha'], 'restore_sha': proposal['base_sha'],
        'since': time.time()}, sort_keys=True), KEY))
    Store._audit(db, 'deployer', KEY, job['id'],
                 f"Switching to {proposal['sha']} failed and restoring {proposal['base_sha']} never proved healthy")


def late(db, job_id):
    if db.execute('SELECT 1 FROM audit WHERE action=? AND target=?', (KEY, job_id)).fetchone():
        return
    job = db.execute('SELECT j.*, d.at AS claimed FROM jobs j JOIN deployments d ON d.job_id=j.id WHERE j.id=?',
                     (job_id,)).fetchone()
    proposal = json.loads(job['proposal'])
    active = db.execute("SELECT value FROM settings WHERE key='active_sha'").fetchone()[0]
    if (active != proposal['base_sha']
            or db.execute('SELECT 1 FROM deployments WHERE at>?', (job['claimed'],)).fetchone()
            or db.execute("SELECT 1 FROM audit WHERE action='runtime_reconciled' AND at>?",
                          (job['claimed'],)).fetchone()):
        return
    mark(db, job, proposal)


def known(db):
    db.execute("UPDATE settings SET value='' WHERE key=?", (KEY,))
