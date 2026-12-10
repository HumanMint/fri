"""The production maintenance window and daily batch cap."""

import datetime as dt
import math
import time

ZONE = 'America/Los_Angeles'
OPENS, CLOSES = dt.time(3, 30), dt.time(7, 30)
WINDOW = f'[{OPENS:%H:%M}, {CLOSES:%H:%M}) {ZONE}'
CLAIM_MARGIN = dt.timedelta(minutes=10)
EARLIEST = 1793059200  # 2026-10-27T00:00Z
DRAINED = 'batch_drained'
clock = time.time


def local(now=None):
    try:
        from zoneinfo import ZoneInfo
        stamp = float(clock() if now is None else now)
        if not math.isfinite(stamp) or stamp < EARLIEST:
            return None
        return dt.datetime.fromtimestamp(stamp, ZoneInfo(ZONE))
    except Exception:
        return None


def closes(margin=dt.timedelta(0)):
    return (dt.datetime.combine(dt.date(2000, 1, 1), CLOSES) - margin).time()


def is_open(now=None, margin=dt.timedelta(0)):
    moment = local(now)
    return moment is not None and OPENS <= moment.time() < closes(margin)


def day_start(now=None):
    moment = local(now)
    if moment is None:
        return None
    return dt.datetime.combine(moment.date(), dt.time(0), tzinfo=moment.tzinfo).timestamp()


def initialize(db):
    db.execute('CREATE TABLE IF NOT EXISTS critical_fixes (job_id TEXT PRIMARY KEY, sha TEXT NOT NULL, '
               'reason TEXT NOT NULL, actor TEXT NOT NULL, at REAL NOT NULL)')


def batch_used(db, job, now=None):
    if db.execute('SELECT 1 FROM critical_fixes WHERE job_id=? AND sha=?',
                  (job['id'], job['approved_sha'])).fetchone():
        return False
    since = day_start(now)
    if since is None:
        return True
    if db.execute("SELECT 1 FROM deployments d LEFT JOIN jobs j ON j.id=d.job_id "
                  "WHERE d.at>=? AND j.kind IS NOT 'rollback'", (since,)).fetchone():
        return True
    return db.execute('SELECT 1 FROM audit WHERE action=? AND at>=?', (DRAINED, since)).fetchone() is not None
