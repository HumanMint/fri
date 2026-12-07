from __future__ import annotations

import calendar
import json
import re
import sqlite3
import time
import uuid
from contextlib import contextmanager
from pathlib import Path

from . import maintenance
from .fri_agent_store import initialize
from .fri_context import ChatSource
from .fri_memory import CONVERSATION_ONLY, TTL, personal_note
from .privacy import clean
from .reviews import pending_notice, pending_review, request_reference

SHA = re.compile(r'^[a-f0-9]{40}$')
ELSEWHERE_SECONDS = 12 * 3600  # A member's exchanges elsewhere in the server, for picking a topic back up.
ELSEWHERE_TURNS = 2
LOOP_ITEMS = 5  # Of each kind of open loop in a conversation.
LOOP_SETTLED_SECONDS = 86400  # A reminder that went out (or didn't) stays visible for a day.
LOOP_UNDERWAY_SECONDS = 3 * 3600  # A game night stays visible while it's probably still on.
# A withdrawn message's fence: as long as a saved exchange is kept, far longer than any turn holding it still runs.
WITHDRAWN_SECONDS = 7 * 86400
# Claude ids Fri may use, beside the plan's catalog (which a refresh replaces, so these are never stored in it).
CLAUDE_MODELS = ('claude-opus-5-5', 'claude-sonnet-5-5', 'claude-haiku-5-5')
PROVIDER_SETTINGS = {'model_provider': ('chatgpt', 'claude'),
                     'claude_chat_model': ('', 'claude-opus-5-5', 'claude-sonnet-5-5')}  # '' = the tier map.
MAX_RECEIPT_COST = 1_000_000_000  # $1,000 per attempt: far above any real call, and keeps every SUM inside int64.
CLAUDE_SOFT_LIMIT = 90_000_000  # Micro-dollars this UTC month: 90% of the API's own monthly limit, the hard stop.
MESSAGE_FENCES = 100000  # Fences by message ID alone kept at most, the oldest going first (gene #149).
WITHDRAWN = 'That message was edited or deleted while Fri was replying.'
SUMMARY_CHANGED = 'What Fri remembered about you changed while it was replying. Ask again for a fresh reply.'
DEPENDENCY_CHANGED = 'Something Fri said earlier changed while it was replying. Ask again for a fresh reply.'
# A saved reply whose model request carried a message since edited or deleted (gene #141): it may repeat those words.
DRAWN = 'Earlier answer drawing on a message since edited or deleted. Nothing from it is retained here.'


def summaries(row):
    """The member summaries a saved reply drew on, with their generations: the speaker's own, and any it may repeat
    through another reply of Fri's (fri #193)."""
    own = [] if row['summary_generation'] is None else [(row['user_id'], row['summary_generation'])]
    others = [(item['user_id'], item['generation']) for item in json.loads(row['summary_dependencies'] or '[]')]
    return [{'user_id': user, 'generation': generation} for user, generation in sorted({*own, *others})]


summaries_of = summaries  # Where an argument of that name hides it (see Store.chat_context).


def messages_of(turn):
    """The Discord messages a saved exchange holds: its own and its burst's."""
    source = json.loads(turn['source']) if turn['source'] else {}
    ids = [source.get('id'), *(row['source']['id'] for row in json.loads(turn['burst'] or '[]'))]
    return sorted({str(i) for i in ids if i})


class Conflict(ValueError):
    pass


class Held(Conflict):
    """Refused for now, not for good: what was asked for depends on a member summary held back until its messages are
    read again (HumanMint/fri#355), and is given or sent once that checks out. The API answers 423, apart from a
    conflict's 409, so Fri can tell the two apart (a delivery isn't recorded as failed)."""


class Store:
    def __init__(self, path: Path):
        self.path = path
        path.parent.mkdir(parents=True, exist_ok=True)
        with self.connection() as db:
            initialize(db)
            from .control_store import initialize as initialize_controls
            initialize_controls(db)
            from .fri_research import initialize as initialize_research
            initialize_research(db)
            from .fri_workspace_store import initialize as initialize_workspace
            initialize_workspace(db)
            from .fri_social_store import initialize as initialize_social
            initialize_social(db)
            from .fri_pending import initialize as initialize_pending
            initialize_pending(db)
            from .fri_mentions import initialize as initialize_mentions
            initialize_mentions(db)
            db.executescript('''
                PRAGMA journal_mode=WAL;
                CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);
                -- New installs default to Claude; an install from before the provider setting (its 'paused' row
                -- already there) keeps the plan it ran on. One statement, before 'paused', so concurrent starts agree.
                INSERT OR IGNORE INTO settings SELECT 'model_provider', CASE WHEN EXISTS (
                    SELECT 1 FROM settings WHERE key='paused') THEN 'chatgpt' ELSE 'claude' END;
                INSERT OR IGNORE INTO settings VALUES ('paused', 'true');
                INSERT OR IGNORE INTO settings VALUES ('active_sha', '');
                INSERT OR IGNORE INTO settings VALUES ('previous_sha', '');
                INSERT OR IGNORE INTO settings VALUES ('code_model', 'gpt-6.2-sol');
                INSERT OR IGNORE INTO settings VALUES ('code_effort', 'high');
                INSERT OR IGNORE INTO settings VALUES ('chat_model', 'gpt-6.2-sol');
                INSERT OR IGNORE INTO settings VALUES ('chat_effort', 'high');
                INSERT OR IGNORE INTO settings VALUES ('models_requested_at', '1');
                INSERT OR IGNORE INTO settings VALUES ('models_refreshed_at', '0');
                INSERT OR IGNORE INTO settings VALUES ('models_error', '');
                INSERT OR IGNORE INTO settings VALUES ('claude_chat_model', '');
                CREATE TABLE IF NOT EXISTS models (
                    id TEXT PRIMARY KEY, name TEXT NOT NULL, efforts TEXT NOT NULL,
                    default_effort TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS jobs (
                    id TEXT PRIMARY KEY, guild_id TEXT NOT NULL, user_id TEXT NOT NULL,
                    source_id TEXT NOT NULL UNIQUE, source_url TEXT NOT NULL, body TEXT NOT NULL,
                    state TEXT NOT NULL DEFAULT 'queued', created REAL NOT NULL, updated REAL NOT NULL,
                    lease TEXT, heartbeat REAL, proposal TEXT, result TEXT, approved_by TEXT,
                    approved_sha TEXT, kind TEXT NOT NULL DEFAULT 'feature', model TEXT, effort TEXT
                );
                CREATE TABLE IF NOT EXISTS usage (
                    attempt_id TEXT PRIMARY KEY, job_id TEXT NOT NULL REFERENCES jobs(id),
                    model TEXT NOT NULL, input_tokens INTEGER, cached_input_tokens INTEGER,
                    output_tokens INTEGER, reasoning_output_tokens INTEGER, turns INTEGER NOT NULL,
                    created REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS memories (
                    id TEXT PRIMARY KEY, guild_id TEXT NOT NULL, body TEXT NOT NULL,
                    source_url TEXT NOT NULL, approved_by TEXT NOT NULL, created REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS audit (
                    id INTEGER PRIMARY KEY, at REAL NOT NULL, actor TEXT NOT NULL,
                    action TEXT NOT NULL, target TEXT NOT NULL, detail TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS deployments (
                    job_id TEXT PRIMARY KEY, sha TEXT NOT NULL, previous_sha TEXT NOT NULL,
                    state TEXT NOT NULL, at REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS deployment_receipts (
                    job_id TEXT PRIMARY KEY, lease TEXT NOT NULL, result TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS review_notices (
                    job_id TEXT PRIMARY KEY REFERENCES jobs(id), phase TEXT NOT NULL,
                    reference TEXT NOT NULL, channel_id TEXT, message_id TEXT,
                    delivered INTEGER NOT NULL DEFAULT 0, lease TEXT, lease_until REAL NOT NULL DEFAULT 0,
                    retry_at REAL NOT NULL DEFAULT 0
                );
                CREATE TABLE IF NOT EXISTS chat_usage (
                    attempt_id TEXT PRIMARY KEY, model TEXT NOT NULL, effort TEXT NOT NULL,
                    status TEXT NOT NULL, at REAL NOT NULL, input_tokens INTEGER,
                    cached_input_tokens INTEGER, output_tokens INTEGER, reasoning_output_tokens INTEGER
                );
                -- Provider and cost beside chat_usage and usage, never in them: an older Gene after a rollback inserts
                -- into those positionally, and ignores these. An attempt with no row here was the plan's, cost unknown.
                CREATE TABLE IF NOT EXISTS chat_usage_cost (
                    attempt_id TEXT PRIMARY KEY, provider TEXT NOT NULL, cost_micros INTEGER, failover TEXT
                );
                CREATE TABLE IF NOT EXISTS usage_cost (
                    attempt_id TEXT PRIMARY KEY, provider TEXT NOT NULL, cost_micros INTEGER
                );
                CREATE TABLE IF NOT EXISTS chat_models (id TEXT PRIMARY KEY);
                CREATE TABLE IF NOT EXISTS chat_revisions (user_id TEXT PRIMARY KEY, revision INTEGER NOT NULL);
                CREATE TABLE IF NOT EXISTS personal_preferences (
                    user_id TEXT PRIMARY KEY, enabled INTEGER NOT NULL
                );
                CREATE TABLE IF NOT EXISTS personal_notes (
                    id INTEGER PRIMARY KEY, guild_id TEXT NOT NULL, channel_id TEXT NOT NULL,
                    user_id TEXT NOT NULL, category TEXT NOT NULL, evidence TEXT NOT NULL, at REAL NOT NULL,
                    UNIQUE(guild_id,channel_id,user_id,category)
                );
                CREATE TABLE IF NOT EXISTS chat_turns (
                    id INTEGER PRIMARY KEY, guild_id TEXT NOT NULL, channel_id TEXT NOT NULL,
                    user_id TEXT NOT NULL, input TEXT NOT NULL, reply TEXT NOT NULL,
                    model TEXT NOT NULL, effort TEXT NOT NULL, at REAL NOT NULL,
                    input_tokens INTEGER, output_tokens INTEGER
                );
                -- A member's message withdrawn after Fri saved an exchange with it (gene #90): its id, never its words.
                CREATE TABLE IF NOT EXISTS chat_turn_withdrawals (
                    guild_id TEXT NOT NULL, user_id TEXT NOT NULL, message_id TEXT NOT NULL, at REAL NOT NULL,
                    PRIMARY KEY(guild_id, user_id, message_id)
                );
                -- A message deleted, not edited (gene #141): its id, its author and their privacy revision then, so
                -- their "forget me" takes it, and a start drops it once their revision moved (an older controller's
                -- erasure leaves this table alone); never its words. Only one whose author is known is kept. As long
                -- as a fence, apart from the fences, which an older controller writes positionally.
                CREATE TABLE IF NOT EXISTS chat_turn_deletions (
                    guild_id TEXT NOT NULL, message_id TEXT NOT NULL, at REAL NOT NULL, user_id TEXT, revision INTEGER,
                    PRIMARY KEY(guild_id, message_id)
                );
                -- A message withdrawn by its ID alone while nothing stored held it yet (gene #149): its id, whether it
                -- was deleted, and its author with their privacy revision then where the controller knows who that is
                -- (see _author), so their "forget me" takes it; never its words. As long as a fence. An older
                -- controller ignores this table, so a start drops a record once its author's revision moved.
                CREATE TABLE IF NOT EXISTS chat_message_fences (
                    guild_id TEXT NOT NULL, message_id TEXT NOT NULL, at REAL NOT NULL, deleted INTEGER NOT NULL DEFAULT 0,
                    user_id TEXT, revision INTEGER, PRIMARY KEY(guild_id, message_id)
                );
                CREATE INDEX IF NOT EXISTS chat_message_fences_by_time ON chat_message_fences(at);
            ''')
            from .repair_store import initialize as initialize_repairs
            initialize_repairs(db)
            from .requester_notices import initialize as initialize_requester_notices
            initialize_requester_notices(db)
            maintenance.initialize(db)
            from .runtime_state import initialize as initialize_runtime_state
            initialize_runtime_state(db)
            columns = {row['name'] for row in db.execute('PRAGMA table_info(jobs)')}
            for name in ('model', 'effort', 'intake_approved_by', 'intake_approved_ref', 'progress'):
                if name not in columns:
                    db.execute(f'ALTER TABLE jobs ADD COLUMN {name} TEXT')
            if 'provenance' not in columns:
                # Other members whose messages shaped a submitted draft, with the revision seen.
                db.execute("ALTER TABLE jobs ADD COLUMN provenance TEXT NOT NULL DEFAULT '[]'")
            if 'attributed' not in columns:
                # Submitted with a provenance list. Older requests may quote anyone with no record of whom.
                db.execute('ALTER TABLE jobs ADD COLUMN attributed INTEGER NOT NULL DEFAULT 0')
            db.execute('CREATE INDEX IF NOT EXISTS jobs_requester ON jobs(guild_id, user_id, updated)')
            if 'source' not in {r['name'] for r in db.execute('PRAGMA table_info(chat_turns)')}:
                db.execute("ALTER TABLE chat_turns ADD COLUMN source TEXT NOT NULL DEFAULT ''")
            from .fri_memory_store import initialize as initialize_personal_notes
            initialize_personal_notes(db)
            from .fri_member_summary import initialize as initialize_summaries
            initialize_summaries(db)
            if 'burst' not in {r['name'] for r in db.execute('PRAGMA table_info(chat_turns)')}:
                db.execute("ALTER TABLE chat_turns ADD COLUMN burst TEXT NOT NULL DEFAULT '[]'")
            columns = {r['name'] for r in db.execute('PRAGMA table_info(chat_turns)')}
            if 'response_kind' not in columns:
                db.execute("ALTER TABLE chat_turns ADD COLUMN response_kind TEXT NOT NULL DEFAULT 'reply'")
            if 'reaction' not in columns:
                db.execute('ALTER TABLE chat_turns ADD COLUMN reaction TEXT')
            if 'allow_closing' not in columns:
                db.execute('ALTER TABLE chat_turns ADD COLUMN allow_closing INTEGER NOT NULL DEFAULT 0')
            if 'provenance' not in columns:
                # Other members whose messages shaped a saved reply, with the privacy revision seen.
                db.execute("ALTER TABLE chat_turns ADD COLUMN provenance TEXT NOT NULL DEFAULT '[]'")
            if 'reply_message_id' not in columns:
                # Fri's delivered Discord message, so later references resolve to these sources.
                db.execute('ALTER TABLE chat_turns ADD COLUMN reply_message_id TEXT')
                db.execute('ALTER TABLE chat_turns ADD COLUMN verbatim INTEGER NOT NULL DEFAULT 0')
            if 'speaker_revision' not in {r['name'] for r in db.execute('PRAGMA table_info(chat_turns)')}:
                # The speaker's revision when saved; references fail closed once it moves.
                db.execute('ALTER TABLE chat_turns ADD COLUMN speaker_revision INTEGER')
            if 'attributed' not in {r['name'] for r in db.execute('PRAGMA table_info(chat_turns)')}:
                # Saved with a provenance list. Older turns, and any a legacy companion writes, may quote
                # other members with no record of whom, so capable companions withhold their replies.
                db.execute('ALTER TABLE chat_turns ADD COLUMN attributed INTEGER NOT NULL DEFAULT 0')
            if 'audience' not in {r['name'] for r in db.execute('PRAGMA table_info(chat_turns)')}:
                # server: said where everyone in the server could read it, so the member's other
                # conversations there may see it. Everything saved before stays where it was said.
                db.execute("ALTER TABLE chat_turns ADD COLUMN audience TEXT NOT NULL DEFAULT 'conversation'")
            if 'summary_generation' not in {r['name'] for r in db.execute('PRAGMA table_info(chat_turns)')}:
                # The member summary's generation the saved reply drew on, if it drew on one (fri #172).
                db.execute('ALTER TABLE chat_turns ADD COLUMN summary_generation INTEGER')
            if 'summary_dependencies' not in {r['name'] for r in db.execute('PRAGMA table_info(chat_turns)')}:
                # Other members' summaries it may repeat through another reply of Fri's, with their generations: a
                # JSON list, or NULL for none (fri #193). An older controller leaves it alone.
                db.execute('ALTER TABLE chat_turns ADD COLUMN summary_dependencies TEXT')
            if 'drew_on' not in {r['name'] for r in db.execute('PRAGMA table_info(chat_turns)')}:
                # The Discord messages its model requests carried besides its own (gene #141): a JSON list, or NULL for
                # none or an older Fri. One withdrawn retires the reply (see _retire_drawn). An older controller
                # leaves it alone.
                db.execute('ALTER TABLE chat_turns ADD COLUMN drew_on TEXT')
            from .saved_answers import initialize as initialize_answers
            initialize_answers(db)
            from .fri_followup_store import initialize as initialize_followups
            initialize_followups(db)
            columns = {r['name'] for r in db.execute('PRAGMA table_info(chat_turn_deletions)')}
            for column, kind in (('user_id', 'TEXT'), ('revision', 'INTEGER')):  # A deletion's author (see _deleted).
                if column not in columns:
                    db.execute(f'ALTER TABLE chat_turn_deletions ADD COLUMN {column} {kind}')
            from .fri_member_summary import erasure_triggers, expiry_triggers, summary_triggers
            from .fri_member_summary import settle as settle_summaries
            erasure_triggers(db)  # They act on later revision moves, an older controller's too; settling moves none.
            summary_triggers(db)  # And on later summaries going (gene #147); settling takes none.
            expiry_triggers(db)  # And on a summary lapsing under one that doesn't check (gene #176).
            settle_summaries(db)
            self._settle_withdrawals(db)
            from .fri_channel_withdrawal import initialize as initialize_channel_withdrawals
            initialize_channel_withdrawals(db)  # Once every table and column its triggers name exists.
            # Existing queued requests have never received intake approval. Fail closed
            # during migration; completed/running jobs and release approvals retain their history.
            db.execute('UPDATE jobs SET state="awaiting_owner" WHERE state="queued" '
                       'AND intake_approved_ref IS NULL AND kind!="repair"')
        path.chmod(0o600)

    @contextmanager
    def connection(self):
        db = sqlite3.connect(self.path, timeout=30)
        db.row_factory = sqlite3.Row
        db.execute('PRAGMA foreign_keys=ON')
        try:
            with db:
                yield db
        finally:
            db.close()

    @staticmethod
    def _audit(db, actor, action, target='', detail=''):
        db.execute('INSERT INTO audit(at,actor,action,target,detail) VALUES (?,?,?,?,?)',
                   (time.time(), actor, action, target, clean(detail)))

    @staticmethod
    def _job(row):
        if row is None:
            raise KeyError('Request not found')
        result = dict(row)
        result['proposal'] = json.loads(result['proposal']) if result['proposal'] else None
        return result

    @staticmethod
    def _setting(db, key):
        return db.execute('SELECT value FROM settings WHERE key=?', (key,)).fetchone()[0]

    def _providers(self, db):
        """The owner's choice and whether this month's spend rules out any Claude attempt."""
        chosen = self._setting(db, 'model_provider')
        month = time.strftime('%Y-%m', time.gmtime())
        start = calendar.timegm(time.strptime(month, '%Y-%m'))
        spent = sum(db.execute(
            f'SELECT coalesce(sum(c.cost_micros),0) FROM {cost} c JOIN {table} u ON u.attempt_id=c.attempt_id '
            f"WHERE c.provider='claude' AND u.{at}>=?", (start,)).fetchone()[0]
            for cost, table, at in (('chat_usage_cost', 'chat_usage', 'at'), ('usage_cost', 'usage', 'created')))
        guarded = spent >= CLAUDE_SOFT_LIMIT
        if guarded:
            # One statement, so two readers at once can't both write it.
            db.execute('INSERT INTO audit(at,actor,action,target,detail) SELECT ?,?,?,?,? WHERE NOT EXISTS '
                       '(SELECT 1 FROM audit WHERE action=? AND target=?)',
                       (time.time(), 'controller', 'claude_spend_guard', month,
                        f'Claude spend {spent} micro-dollars reached the {CLAUDE_SOFT_LIMIT} soft limit',
                        'claude_spend_guard', month))
        return {'provider': 'chatgpt' if guarded else chosen, 'model_provider': chosen,
                'claude_chat_model': self._setting(db, 'claude_chat_model'),
                'claude_spend_guard': guarded}

    def status(self):
        with self.connection() as db:
            # The controller health check runs even when nobody chats with Fri.
            from .fri_pending import TTL as pending_ttl
            db.execute('DELETE FROM chat_pending WHERE created<?', (time.time()-pending_ttl,))
            db.execute('DELETE FROM chat_turns WHERE at<?', (time.time() - 7 * 86400,))
            from .fri_followup_store import prune as prune_followups
            prune_followups(db, time.time())
            db.execute('DELETE FROM personal_notes WHERE at<?', (time.time() - TTL,))
            db.execute('DELETE FROM web_research WHERE created<?', (time.time()-86400,))
            db.execute('DELETE FROM web_requests WHERE created<?', (time.time()-600,))
            db.execute('DELETE FROM web_request_sources WHERE created<?', (time.time()-600,))
            db.execute('DELETE FROM mention_grants WHERE expires<?', (time.time()-600,))
            db.execute('DELETE FROM chat_message_fences WHERE at<?', (time.time()-WITHDRAWN_SECONDS,))  # Gene #149.
            from .fri_reply_checks import prune as prune_reply_checks
            prune_reply_checks(db)
            from .fri_member_summary import prune as prune_summaries
            prune_summaries(db)
            from .runtime_state import current as runtime_unknown
            return {
                'paused': self._setting(db, 'paused') == 'true',
                'active_sha': self._setting(db, 'active_sha'),
                'previous_sha': self._setting(db, 'previous_sha'),
                # Set when a failed deployment's restore never proved healthy: active_sha may not be running.
                'runtime_unknown': runtime_unknown(db),
                'model': self._setting(db, 'code_model'),
                'effort': self._setting(db, 'code_effort') or 'model default',
                'chat_model': self._setting(db, 'chat_model'),
                'chat_effort': self._setting(db, 'chat_effort'),
                'auto_repairs_enabled': self._setting(db, 'repair_policy') == 'existing-features-v1',
                **self._providers(db),
                'jobs': {r['state']: r['n'] for r in db.execute(
                    'SELECT state, count(*) AS n FROM jobs GROUP BY state')},
            }

    def set_paused(self, paused: bool, actor: str):
        with self.connection() as db:
            db.execute('UPDATE settings SET value=? WHERE key="paused"',
                       ('true' if paused else 'false',))
            self._audit(db, actor, 'pause' if paused else 'resume')

    def bootstrap(self, sha: str):
        if not SHA.fullmatch(sha):
            raise ValueError('A full commit SHA is required')
        with self.connection() as db:
            db.execute('BEGIN IMMEDIATE')
            if self._setting(db, 'active_sha'):
                raise Conflict('An active release already exists')
            db.execute('UPDATE settings SET value=? WHERE key="active_sha"', (sha,))
            self._audit(db, 'installer', 'bootstrap', sha)

    def request(self, guild_id: str, user_id: str, source_id: str, source_url: str, body: str, provenance=None,
                revision=None):
        # None: a companion that doesn't track sources. A list, even empty, is complete attribution.
        attributed = provenance is not None
        body = clean(body)
        if len(body) < 5:
            raise ValueError('Describe the request in at least five characters')
        with self.connection() as db:
            db.execute('BEGIN IMMEDIATE')
            existing = db.execute('SELECT * FROM jobs WHERE source_id=?', (source_id,)).fetchone()
            if existing:
                return self._job(existing)
            # Checked in the creating transaction: an erasure can't slip in after the companion's fence.
            if revision is not None and self._privacy_state(db, user_id)[0] != revision:
                raise Conflict('Your privacy settings changed while this draft was open. Draft it again.')
            provenance = self._checked_provenance(db, user_id, provenance or ())
            pending = db.execute('SELECT count(*) FROM jobs WHERE user_id=? AND state IN '
                                 '("awaiting_owner","queued","building","review","approved","deploying")',
                                 (user_id,)).fetchone()[0]
            if pending >= 3:
                raise Conflict('You already have three open requests; finish one first')
            job_id = uuid.uuid4().hex[:12]
            now = time.time()
            db.execute('INSERT INTO jobs(id,guild_id,user_id,source_id,source_url,body,created,updated,state,provenance,'
                       'attributed) VALUES (?,?,?,?,?,?,?,?,"awaiting_owner",?,?)',
                       (job_id, guild_id, user_id, source_id, source_url, body, now, now, json.dumps(provenance), attributed))
            self._audit(db, user_id, 'request', job_id)
            return self._job(db.execute('SELECT * FROM jobs WHERE id=?', (job_id,)).fetchone())

    def review_decision(self, job_id, phase, reference, decision, actor):
        with self.connection() as db:
            db.execute('BEGIN IMMEDIATE')
            job = self._job(db.execute('SELECT * FROM jobs WHERE id=?', (job_id,)).fetchone())
            if pending_review(job, self._setting(db, 'active_sha')) != (phase, reference):
                raise Conflict('This review is out of date. Open the current request before deciding')
            if decision == 'reject':
                db.execute('UPDATE jobs SET state="rejected",updated=? WHERE id=?', (time.time(), job_id))
                self._audit(db, actor, 'reject', job_id, phase)
            elif decision == 'approve' and phase == 'intake':
                db.execute('UPDATE jobs SET state="queued",intake_approved_by=?,intake_approved_ref=?,'
                           'updated=? WHERE id=?', (actor, reference, time.time(), job_id))
                self._audit(db, actor, 'allow_coding', job_id, reference)
            elif decision == 'approve' and phase == 'release':
                db.execute('UPDATE jobs SET state="approved",approved_by=?,approved_sha=?,updated=? WHERE id=?',
                           (actor, reference, time.time(), job_id))
                self._audit(db, actor, 'approve', job_id, reference)
            else:
                raise ValueError('Unknown review decision')

    def claim_review_notice(self):
        """Lease one current review notification, retaining message IDs across phases/restarts."""
        with self.connection() as db:
            db.execute('BEGIN IMMEDIATE')
            now = time.time()
            active = self._setting(db, 'active_sha')
            # A repair its checks handed to the owner is a feature job by then, with no intake approval;
            # repair intake recorded it, so the owner still hears how the release they approved went.
            rows = db.execute('SELECT * FROM jobs WHERE state IN ("awaiting_owner","review") OR (updated>? '
                              'AND (intake_approved_ref IS NOT NULL OR kind IN ("rollback","repair") '
                              'OR id IN (SELECT job_id FROM repair_jobs))) ORDER BY updated',
                              (now - 7 * 86400,)).fetchall()
            for row in rows:
                job = self._job(row)
                current = pending_notice(job, active)
                if not current:
                    continue
                phase, reference = current
                notice = db.execute('SELECT * FROM review_notices WHERE job_id=?', (job['id'],)).fetchone()
                if notice and notice['lease_until'] > now:
                    continue
                same = notice and (notice['phase'], notice['reference']) == current
                if same and (notice['delivered'] or notice['retry_at'] > now):
                    continue
                lease = uuid.uuid4().hex
                db.execute('INSERT INTO review_notices(job_id,phase,reference,lease,lease_until) VALUES (?,?,?,?,?) '
                           'ON CONFLICT(job_id) DO UPDATE SET phase=excluded.phase,reference=excluded.reference,'
                           'lease=excluded.lease,lease_until=excluded.lease_until,delivered=0,retry_at=0',
                           (job['id'], phase, reference, lease, now + 120))
                return {'job': job, 'phase': phase, 'reference': reference, 'lease': lease,
                        'channel_id': notice['channel_id'] if notice else None,
                        'message_id': notice['message_id'] if notice else None}
            return None

    def finish_review_notice(self, job_id, lease, channel_id='', message_id=''):
        with self.connection() as db:
            db.execute('BEGIN IMMEDIATE')
            notice = db.execute('SELECT * FROM review_notices WHERE job_id=?', (job_id,)).fetchone()
            if not notice or notice['lease'] != lease:
                raise Conflict('The notification lease has changed')
            if channel_id and message_id:
                db.execute('UPDATE review_notices SET channel_id=?,message_id=?,delivered=1,lease=NULL,'
                           'lease_until=0 WHERE job_id=?', (channel_id, message_id, job_id))
            else:
                db.execute('UPDATE review_notices SET lease=NULL,lease_until=0,retry_at=? WHERE job_id=?',
                           (time.time() + 600, job_id))
                self._audit(db, 'runtime', 'owner_dm_unavailable', job_id,
                            'Request remains gated; owner can use the workshop review panel.')

    def get(self, job_id):
        with self.connection() as db:
            return self._job(db.execute('SELECT * FROM jobs WHERE id=?', (job_id,)).fetchone())

    def recent(self, guild_id=None):
        with self.connection() as db:
            return [self._job(r) for r in db.execute(
                'SELECT * FROM jobs WHERE (? IS NULL OR guild_id=?) ORDER BY created DESC LIMIT 20',
                (guild_id, guild_id))]

    def claim(self):
        with self.connection() as db:
            db.execute('BEGIN IMMEDIATE')
            # A crashed worker needs an explicit new request; do not run duplicated jobs silently.
            expired = list(db.execute('SELECT id FROM jobs WHERE state="building" AND heartbeat<?',
                                      (time.time() - 7200,)))
            for row in expired:
                db.execute('UPDATE jobs SET state="failed",lease=NULL,result=?,updated=? WHERE id=?',
                           ('Worker lease expired. Inspect the job before retrying.', time.time(), row[0]))
                self._audit(db, 'controller', 'lease_expired', row[0])
            if self._setting(db, 'paused') == 'true':
                return None
            if db.execute('SELECT 1 FROM jobs WHERE state IN ("building","deploying")').fetchone():
                return None
            if not self._setting(db, 'active_sha'):
                return None
            model = self._setting(db, 'code_model')
            catalog = db.execute('SELECT * FROM models WHERE id=?', (model,)).fetchone()
            if catalog is None:
                return None
            effort = self._setting(db, 'code_effort') or catalog['default_effort']
            row = db.execute('SELECT * FROM jobs WHERE state="queued" ORDER BY created LIMIT 1').fetchone()
            if row is None:
                return None
            from .repair_store import eligible, escalate, record
            if row['kind'] == 'repair' and not eligible(self, db, dict(row)):
                escalate(self, db, row['id'], 'Automatic repair authorization expired or the live version changed.')
                return None
            if row['kind'] != 'repair' and (not row['intake_approved_by'] or row['intake_approved_ref'] != request_reference(dict(row))):
                db.execute('UPDATE jobs SET state="awaiting_owner",intake_approved_by=NULL,'
                           'intake_approved_ref=NULL WHERE id=?', (row['id'],))
                return None
            lease = uuid.uuid4().hex
            db.execute('UPDATE jobs SET state="building",lease=?,heartbeat=?,updated=?,model=?,effort=? WHERE id=?',
                       (lease, time.time(), time.time(), model, effort, row['id']))
            self._audit(db, 'worker', 'claim', row['id'])
            job = self._job(db.execute('SELECT * FROM jobs WHERE id=?', (row['id'],)).fetchone())
            job['base_sha'] = self._setting(db, 'active_sha')
            job['memories'] = [dict(r) for r in db.execute('SELECT * FROM memories ORDER BY created')]
            if job['kind'] == 'repair':
                job['repair'] = record(db, job['id'])
                job['memories'] = []
            return job

    @staticmethod
    def _leased(db, job_id, lease, state='building'):
        row = db.execute('SELECT * FROM jobs WHERE id=?', (job_id,)).fetchone()
        if not row or row['state'] != state or row['lease'] != lease:
            raise Conflict('The job lease or state has changed')
        return row

    def heartbeat(self, job_id, lease, progress=''):
        with self.connection() as db:
            self._leased(db, job_id, lease)
            db.execute('UPDATE jobs SET heartbeat=? WHERE id=?', (time.time(), job_id))
            if progress:
                db.execute('UPDATE jobs SET progress=?,updated=? WHERE id=?',
                           (progress, time.time(), job_id))

    def finish_build(self, job_id, lease, proposal: dict | None, error: str = '', outcome='failed'):
        with self.connection() as db:
            db.execute('BEGIN IMMEDIATE')
            row = self._leased(db, job_id, lease)
            if proposal:
                for key in ('sha', 'base_sha'):
                    if not SHA.fullmatch(proposal.get(key, '')):
                        raise ValueError('Proposal must identify complete commit hashes')
                if proposal['sha'] == proposal['base_sha']:
                    raise ValueError('The proposal contains no change')
                if not proposal.get('tests_passed') or not proposal.get('branch', '').startswith('codex/'):
                    raise ValueError('A tested, published feature branch is required')
            if outcome not in ('failed', 'needs_attention'):
                raise ValueError('Invalid build outcome')
            state = 'review' if proposal else outcome
            db.execute('UPDATE jobs SET state=?,proposal=?,result=?,lease=NULL,progress=NULL,updated=? WHERE id=?',
                       (state, json.dumps(proposal) if proposal else None, clean(error), time.time(), job_id))
            self._audit(db, 'worker', state, job_id)
            if row['kind'] == 'repair':
                from .repair_policy import ACTOR
                from .repair_store import eligible, escalate
                if proposal and eligible(self, db, dict(row), proposal):
                    db.execute('UPDATE jobs SET state="approved",approved_by=?,approved_sha=? WHERE id=?',
                               (ACTOR, proposal['sha'], job_id))
                    self._audit(db, ACTOR, 'verified_repair_authorized', job_id, proposal['sha'])
                else:
                    escalate(self, db, job_id, error or 'Automatic verification or independent review did not authorize this repair.',
                             'review' if proposal else 'awaiting_owner')

    def approve(self, job_id, sha, actor):
        with self.connection() as db:
            db.execute('BEGIN IMMEDIATE')
            job = self._job(db.execute('SELECT * FROM jobs WHERE id=?', (job_id,)).fetchone())
            if job['state'] != 'review' or not job['proposal']:
                raise Conflict('This request is not awaiting approval')
            if sha != job['proposal']['sha']:
                raise Conflict('Approval must name the exact full commit SHA shown in the proposal')
            if job['proposal']['base_sha'] != self._setting(db, 'active_sha'):
                raise Conflict('The live version changed. This proposal must be rebuilt and retested')
            db.execute('UPDATE jobs SET state="approved",approved_by=?,approved_sha=?,updated=? WHERE id=?',
                       (actor, sha, time.time(), job_id))
            self._audit(db, actor, 'approve', job_id, sha)

    def reject(self, job_id, actor):
        with self.connection() as db:
            db.execute('BEGIN IMMEDIATE')
            job = self._job(db.execute('SELECT * FROM jobs WHERE id=?', (job_id,)).fetchone())
            if job['state'] not in ('awaiting_owner', 'queued', 'review', 'approved'):
                raise Conflict('Only queued or pending proposals can be rejected')
            db.execute('UPDATE jobs SET state="rejected",updated=? WHERE id=?', (time.time(), job_id))
            self._audit(db, actor, 'reject', job_id)

    def rollback(self, guild_id, actor, expected_sha=None):
        with self.connection() as db:
            db.execute('BEGIN IMMEDIATE')
            previous = self._setting(db, 'previous_sha')
            current = self._setting(db, 'active_sha')
            if not previous:
                raise Conflict('No previous healthy release is available')
            if expected_sha is not None and expected_sha != previous:
                raise Conflict('The previous release changed. Reopen rollback before approving it')
            job_id = uuid.uuid4().hex[:12]
            proposal = {'sha': previous, 'base_sha': current, 'summary': 'Owner-requested rollback'}
            now = time.time()
            db.execute('INSERT INTO jobs(id,guild_id,user_id,source_id,source_url,body,state,created,updated,'
                       'proposal,approved_by,approved_sha,kind) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)',
                       (job_id, guild_id, actor, 'rollback:' + job_id, '', 'Roll back Gene', 'approved',
                        now, now, json.dumps(proposal), actor, previous, 'rollback'))
            self._audit(db, actor, 'rollback', job_id, previous)
            return self._job(db.execute('SELECT * FROM jobs WHERE id=?', (job_id,)).fetchone())

    def claim_deploy(self):
        with self.connection() as db:
            db.execute('BEGIN IMMEDIATE')
            # Never auto-expire a deployment lease: a crash requires reconciliation with the live runtime.
            if self._setting(db, 'paused') == 'true':
                return None
            if db.execute('SELECT 1 FROM jobs WHERE state IN ("deploying","building")').fetchone():
                return None
            rows = db.execute('SELECT * FROM jobs WHERE state="approved" ORDER BY updated').fetchall()
            # Outside the maintenance window approved work waits for the next one, untouched; an owner's
            # rollback restores service at any hour. Claims stop early enough for the switch to start in time.
            window = maintenance.is_open(margin=maintenance.CLAIM_MARGIN)
            from .runtime_state import current as runtime_unknown
            unknown = runtime_unknown(db)
            for row in rows:
                job = self._job(row)
                if not window and job['kind'] != 'rollback':
                    continue
                # Nothing proves which release is running, so approved work waits for a maintainer, untouched.
                # A rollback still restores service: it proves its release healthy or puts the last one back.
                if unknown and job['kind'] != 'rollback':
                    continue
                if job['kind'] != 'rollback' and maintenance.batch_used(db, job):
                    continue  # Today's one production batch is used: the job waits for a later day, untouched.
                proposal = job['proposal']
                if job['kind'] == 'repair':
                    from .repair_policy import ACTOR
                    from .repair_store import eligible, escalate
                    if job['approved_by'] != ACTOR or not eligible(self, db, job, proposal):
                        escalate(self, db, job['id'], 'Automatic repair authorization is no longer current.', 'review')
                        continue
                if (proposal['base_sha'] != self._setting(db, 'active_sha')
                        or proposal['sha'] != job['approved_sha']):
                    db.execute('UPDATE jobs SET state="failed",result=? WHERE id=?',
                               ('Stale approval; live version changed. Rebuild required.', job['id']))
                    continue
                lease = uuid.uuid4().hex
                db.execute('UPDATE jobs SET state="deploying",lease=?,updated=? WHERE id=?',
                           (lease, time.time(), job['id']))
                db.execute('INSERT INTO deployments VALUES (?,?,?,?,?)',
                           (job['id'], proposal['sha'], proposal['base_sha'], 'deploying', time.time()))
                self._audit(db, 'deployer', 'deploy_start', job['id'], proposal['sha'])
                return self._job(db.execute('SELECT * FROM jobs WHERE id=?', (job['id'],)).fetchone())
            return None

    def finish_deploy(self, job_id, lease, success, detail, runtime_unknown=False):
        """runtime_unknown: the deployer stopped Red and no release proved healthy after, restore included."""
        if success and runtime_unknown:
            raise ValueError('A release that proved healthy is a known runtime')
        detail = clean(detail)
        # The receipt every controller records and compares a replay with; the runtime evidence stays outside it,
        # so a receipt one side of an upgrade or rollback committed still matches its replay on the other.
        result = json.dumps({'success': success, 'detail': detail}, sort_keys=True)
        from . import runtime_state
        with self.connection() as db:
            db.execute('BEGIN IMMEDIATE')
            receipt = db.execute('SELECT lease,result FROM deployment_receipts WHERE job_id=?',
                                 (job_id,)).fetchone()
            if receipt:
                if receipt['lease'] != lease or receipt['result'] != result:
                    raise Conflict('Deployment completion differs from the recorded receipt')
                if runtime_unknown:  # Perhaps committed by a controller that ignored it.
                    runtime_state.late(db, job_id)
                return  # A lost acknowledgement must not reapply or rewind a release.
            row = self._leased(db, job_id, lease, 'deploying')
            proposal = json.loads(row['proposal'])
            if success:
                db.execute('UPDATE settings SET value=? WHERE key="previous_sha"', (proposal['base_sha'],))
                db.execute('UPDATE settings SET value=? WHERE key="active_sha"', (proposal['sha'],))
                if runtime_state.current(db):  # The deployer just saw this release healthy: what's running is known.
                    runtime_state.known(db)
                    self._audit(db, 'deployer', 'runtime_known', job_id, proposal['sha'])
            elif runtime_unknown:
                runtime_state.mark(db, dict(row), proposal)
            state = 'deployed' if success else 'failed'
            db.execute('UPDATE jobs SET state=?,result=?,lease=NULL,updated=? WHERE id=?',
                       (state, clean(detail), time.time(), job_id))
            db.execute('UPDATE deployments SET state=? WHERE job_id=?', (state, job_id))
            db.execute('INSERT INTO deployment_receipts VALUES (?,?,?)', (job_id, lease, result))
            self._audit(db, 'deployer', state, job_id, detail)

    @staticmethod
    def _cost(provider, cost_micros):
        if provider not in (None, 'chatgpt', 'claude'):
            raise ValueError('Unknown model provider')
        if cost_micros is not None and (type(cost_micros) is not int or not 0 <= cost_micros <= MAX_RECEIPT_COST):
            raise ValueError('Cost must be nonnegative integer micro-dollars or unknown')
        return provider or 'chatgpt'

    def add_usage(self, job_id, lease, attempt_id, model, counters, provider=None, cost_micros=None):
        keys = ('input_tokens', 'cached_input_tokens', 'output_tokens', 'reasoning_output_tokens')
        for key in keys:
            value = counters.get(key)
            if value is not None and (not isinstance(value, int) or isinstance(value, bool) or value < 0):
                raise ValueError('Usage counters must be nonnegative integers or unknown')
        priced = self._cost(provider, cost_micros)
        with self.connection() as db:
            self._leased(db, job_id, lease)
            # Each execution gets an attempt id. Retrying the POST cannot double count it.
            db.execute('INSERT OR IGNORE INTO usage VALUES (?,?,?,?,?,?,?,?,?)',
                       (attempt_id, job_id, model, *(counters.get(k) for k in keys),
                        counters.get('turns', 0), time.time()))
            if provider or cost_micros is not None:
                db.execute('INSERT OR IGNORE INTO usage_cost VALUES (?,?,?)', (attempt_id, priced, cost_micros))

    def usage(self):
        with self.connection() as db:
            return [dict(r) for r in db.execute('SELECT model, coalesce(c.provider,"chatgpt") AS provider, '
                'count(*) AS attempts, '
                'sum(input_tokens) AS input_tokens, sum(cached_input_tokens) AS cached_input_tokens, '
                'sum(output_tokens) AS output_tokens, '
                'sum(input_tokens IS NULL OR output_tokens IS NULL) AS unknown_attempts, '
                'sum(c.cost_micros) AS cost_micros, sum(c.cost_micros IS NULL) AS unknown_cost_attempts '
                'FROM usage u LEFT JOIN usage_cost c ON c.attempt_id=u.attempt_id GROUP BY model, 2')]

    def add_chat_usage(self, attempt_id, model, effort, status, counters, role='conversation', provider=None,
                       cost_micros=None, failover=None):
        keys = ('input_tokens', 'cached_input_tokens', 'output_tokens', 'reasoning_output_tokens')
        for key in keys:
            value = counters.get(key)
            if value is not None and (type(value) is not int or value < 0):
                raise ValueError('Usage counters must be nonnegative integers or unknown')
        priced = self._cost(provider, cost_micros)
        with self.connection() as db:
            # Contains no user IDs or conversation text; clearing history preserves totals.
            db.execute('INSERT OR IGNORE INTO chat_usage VALUES (?,?,?,?,?,?,?,?,?)',
                       (attempt_id, model, effort, status, time.time(), *(counters.get(k) for k in keys)))
            db.execute('INSERT OR IGNORE INTO agent_usage_roles VALUES (?,?)', (attempt_id, role))
            if not (provider or cost_micros is not None or failover):
                return None
            metadata = (priced, cost_micros, failover and clean(failover, 40))
            db.execute('INSERT OR IGNORE INTO chat_usage_cost VALUES (?,?,?,?)', (attempt_id, *metadata))
            stored = db.execute('SELECT provider,cost_micros,failover FROM chat_usage_cost WHERE attempt_id=?',
                                (attempt_id,)).fetchone()
            return tuple(stored) == metadata

    def chat_usage(self):
        with self.connection() as db:
            return [dict(r) for r in db.execute('SELECT model, effort, coalesce(c.provider,"chatgpt") AS provider, '
                'count(*) AS attempts, '
                'sum(input_tokens) AS input_tokens, sum(cached_input_tokens) AS cached_input_tokens, '
                'sum(output_tokens) AS output_tokens, sum(reasoning_output_tokens) AS reasoning_output_tokens, '
                'sum(status != "completed") AS failed_attempts, '
                'sum(input_tokens IS NULL OR output_tokens IS NULL) AS unknown_attempts, '
                'sum(c.cost_micros) AS cost_micros, sum(c.cost_micros IS NULL) AS unknown_cost_attempts '
                'FROM chat_usage u LEFT JOIN chat_usage_cost c ON c.attempt_id=u.attempt_id '
                'GROUP BY model, effort, 3')]

    def memories(self, guild_id):
        with self.connection() as db:
            return [dict(r) for r in db.execute('SELECT * FROM memories WHERE guild_id=? ORDER BY created',
                                               (guild_id,))]

    def remember(self, guild_id, actor, body, source_url):
        with self.connection() as db:
            memory_id = uuid.uuid4().hex[:12]
            db.execute('INSERT INTO memories VALUES (?,?,?,?,?,?)',
                       (memory_id, guild_id, clean(body, 1000), source_url, actor, time.time()))
            self._audit(db, actor, 'remember', memory_id)
            return memory_id

    def forget(self, memory_id, guild_id, actor):
        with self.connection() as db:
            db.execute('DELETE FROM memories WHERE id=? AND guild_id=?', (memory_id, guild_id))
            self._audit(db, actor, 'forget', memory_id)

    # Where the controller records who wrote a message by its ID: a saved turn's own message, a fenced or deleted one with
    # its author, a pending question's, a ping's grant and a research permit, each made for that message's author.
    MESSAGE_AUTHORS = (("SELECT user_id FROM chat_turns WHERE json_extract(NULLIF(source,''),'$.id')=?"),
                       # And a burst's earlier messages, the same member's (Sol round 2 of #213).
                       ("SELECT user_id FROM chat_turns WHERE EXISTS (SELECT 1 FROM json_each(chat_turns.burst) b "
                        "WHERE json_extract(b.value,'$.source.id')=?)"),
                       'SELECT user_id FROM chat_message_fences WHERE message_id=? AND user_id IS NOT NULL',
                       'SELECT user_id FROM chat_turn_deletions WHERE message_id=? AND user_id IS NOT NULL',
                       'SELECT user_id FROM chat_pending WHERE source_id=?',
                       'SELECT user_id FROM mention_grants WHERE source_id=?',
                       'SELECT user_id FROM web_requests WHERE source_id=?')

    def someone_elses(self, message_id, user_id):
        """Whether the controller has this message recorded as another member's (see MESSAGE_AUTHORS): then it never
        dates an erasure of this one's (Sol round 1 of #213)."""
        with self.connection() as db:
            return self.someone_elses_in(db, message_id, user_id)

    @classmethod
    def someone_elses_in(cls, db, message_id, user_id):
        """someone_elses, read in a transaction already open: a memory edit's (HumanMint/gene#223)."""
        for query in cls.MESSAGE_AUTHORS:
            try:
                if any(str(row[0]) != str(user_id) for row in db.execute(query, (str(message_id),))):
                    return True
            except sqlite3.OperationalError:  # A table this store never set up.
                continue
        return False

    def erase_user(self, user_id, discord_at=None, margin=0):
        self.personal_control(user_id, 'disable', discord_at, margin)
        with self.connection() as db:
            db.execute('BEGIN IMMEDIATE')
            self._erase_jobs(db, db.execute('SELECT id,proposal FROM jobs WHERE user_id=?', (user_id,)).fetchall(),
                             '[User request erased]', 'deleted')
            db.execute('DELETE FROM memories WHERE approved_by=?', (user_id,))
            db.execute('UPDATE audit SET actor="deleted" WHERE actor=?', (user_id,))
            db.execute('UPDATE jobs SET approved_by="deleted" WHERE approved_by=?', (user_id,))
            db.execute('UPDATE jobs SET intake_approved_by="deleted" WHERE intake_approved_by=?', (user_id,))

    def chat_context(self, guild_id, channel_id, user_id, profiles=True, summaries=False, sources=False,
                     dependencies=False):
        """profiles=False is an older Fri: only this conversation's notes, as before profiles existed.

        summaries: a Fri that knows the member summary, which it alone may pass to its model and recheck.
        An older one never gets it, so it can't reach a model that wasn't told what it is.
        sources: a Fri that keeps what a withdrawn message taught out of its requests until its withdrawal lands (fri
        #215). Each note's messages come beside the notes, never in them (an older Fri passes the notes to its model
        whole), and each exchange elsewhere names its own. Everything else is as it was.
        dependencies: a Fri whose turn depends on what its saved history drew on (fri #216). Each saved exchange whose
        reply drew on a member's summary, the member's own or another's through Fri's earlier replies, names those
        summaries with their generations (`summaries`), as the sources lookup does. Fri's model reads none of it.
        """
        with self.connection() as db:
            db.execute('DELETE FROM web_research WHERE created<?', (time.time()-86400,))
            db.execute('DELETE FROM web_requests WHERE created<?', (time.time()-600,))
            db.execute('DELETE FROM web_request_sources WHERE created<?', (time.time()-600,))
            db.execute('DELETE FROM chat_turns WHERE at<?', (time.time() - 7 * 86400,))
            db.execute('DELETE FROM chat_turn_withdrawals WHERE at<?', (time.time() - WITHDRAWN_SECONDS,))
            db.execute('DELETE FROM chat_turn_deletions WHERE at<?', (time.time() - WITHDRAWN_SECONDS,))
            db.execute('DELETE FROM chat_message_fences WHERE at<?', (time.time() - WITHDRAWN_SECONDS,))
            profile = self._personal_context(db, guild_id, channel_id, user_id, profiles, origins=profiles,
                                             sources=sources)
            # Where each profile note was said, beside the notes rather than in them: an older Fri passes the
            # notes to its model whole. A newer one drops a note said where not everyone can read now (fri #98).
            origins = [note.pop('origin') for note in profile['notes']] if profiles else None
            learned = [note.pop('sources') for note in profile['notes']] if sources else None
            # Before the turns: a summary that lapses as it's read retires the replies that drew on it (fri #172).
            summary = self._member_summary(db, guild_id, user_id) if summaries and profile['enabled'] else None
            revision = db.execute('SELECT revision FROM chat_revisions WHERE user_id=?', (user_id,)).fetchone()
            if dependencies:  # A summary those turns drew on that lapsed goes first, and the replies with it (gene #120).
                from .fri_member_summary import lapsed
                drew = {item['user_id'] for row in db.execute(
                    'SELECT user_id,summary_generation,summary_dependencies FROM chat_turns WHERE guild_id=? AND '
                    'channel_id=? AND user_id=? ORDER BY id DESC LIMIT 6', (guild_id, channel_id, user_id))
                    for item in summaries_of(row)}
                for user in sorted(drew):
                    lapsed(db, guild_id, user)
            turns = [dict(row) for row in db.execute(
                'SELECT id,input,reply,verbatim,answer_messages_unknown,source,at,response_kind,reaction,allow_closing,burst,provenance,attributed,'
                "user_id,summary_generation,summary_dependencies,CASE WHEN answer_retired=0 THEN coalesce(reply_message_id,answer_key) END AS answer_id FROM chat_turns "
                'WHERE guild_id=? AND channel_id=? AND user_id=? '
                'ORDER BY id DESC LIMIT 6', (guild_id, channel_id, user_id))][::-1]
            turns = self._current_turns(db, turns)
            from .fri_member_summary import HELD_REPLY, holding
            from .saved_answers import UNKNOWN, retirement_markers
            for turn in turns:
                if not turn.pop('verbatim') and turn['reply'] in retirement_markers():
                    turn['answer_id'] = None
                if turn.pop('answer_messages_unknown'):
                    turn['reply'], turn['answer_id'] = UNKNOWN, None
                drew = summaries_of(turn)
                for key in ('user_id', 'summary_generation', 'summary_dependencies'):
                    turn.pop(key)
                if drew and holding(db, guild_id, drew):  # Withheld while a summary it drew on is (HumanMint/fri#355).
                    turn['reply'], drew = HELD_REPLY, []
                    turn.pop('answer_id', None)
                if dependencies and drew:
                    turn['summaries'] = drew
                turn['burst'] = json.loads(turn['burst'])
                turn['attributed'] = bool(turn['attributed'])
                source = turn.pop('source')
                recorded = turn.pop('at')
                turn['source'] = ChatSource.model_validate_json(source).evidence() if source else {
                    'kind': 'legacy_unverified', 'recorded_at': recorded}
            facts = [row[0] for row in db.execute('SELECT body FROM memories WHERE guild_id=? '
                                                  'ORDER BY created DESC LIMIT 20', (guild_id,))]
            from .fri_pending import read as read_pending
            pending = read_pending(db, guild_id, channel_id, user_id, revision[0] if revision else 0)
            if pending and self._held_question(db, guild_id, channel_id, user_id, pending):
                pending = None
            return {'pending': pending, 'turns': turns, 'facts': facts, 'revision': revision[0] if revision else 0,
                    'elsewhere': self._elsewhere(db, guild_id, channel_id, user_id, sources)
                    if profiles and profile['enabled'] else [],
                    'requests': self._own_requests(db, guild_id, channel_id, user_id) if profile['enabled'] else [],
                    'loops': self._open_loops(db, guild_id, channel_id, user_id, revision[0] if revision else 0,
                                              profile['enabled']),
                    'web_research': [json.loads(row[0]) for row in db.execute(
                        'SELECT receipt FROM web_research WHERE guild_id=? AND channel_id=? AND user_id=? ORDER BY id DESC LIMIT 3',
                        (guild_id, channel_id, user_id))],
                    'personal_memory': profile,
                    **({'profile_origins': origins} if profiles else {}),
                    **({'note_sources': learned} if sources else {}),
                    **({'member_summary': summary} if summaries else {}),
                    'model': self._setting(db, 'chat_model'), 'effort': self._setting(db, 'chat_effort'),
                    **self._providers(db)}

    @staticmethod
    def _member_summary(db, guild_id, user_id):
        """With its generation, which a turn that drew on it sends back (gene #91). Read first: a withdrawal between
        the two reads leaves the turn the older one, which it then fails on."""
        from .fri_member_summary import generation, read, view
        current = generation(db, guild_id, user_id)
        summary = view(read(db, guild_id, user_id))
        return summary and {**summary, 'generation': current}

    @staticmethod
    def _held_question(db, guild_id, conversation, user_id, pending):
        """Whether the turn that left this question open drew on a summary held back until it's read again: the
        question is the model's words, so it waits too (HumanMint/fri#355)."""
        from .fri_member_summary import holding
        asked = str((pending.get('source') or {}).get('id', ''))
        return any(holding(db, guild_id, summaries(row)) for row in db.execute(
            "SELECT user_id,summary_generation,summary_dependencies FROM chat_turns WHERE guild_id=? AND channel_id=? "
            "AND user_id=? AND json_extract(NULLIF(source,''),'$.id')=?", (guild_id, conversation, user_id, asked)))

    def _elsewhere(self, db, guild_id, conversation, user_id, sources=False):
        """What the member said to Fri lately in the server's other everyone-readable conversations.

        Only their own words, said where everyone could read them. Fri's replies stay out: one can
        draw on a note or exchange that belongs to its own conversation. Private ones never appear.
        Provenance stays with each one: the member's words can repeat someone else's, so a reply built
        on them inherits it and goes when that person erases. sources: each also names its messages (see chat_context).
        """
        since = time.time()-ELSEWHERE_SECONDS
        # A member keeps a few exchanges per conversation, so every candidate is read before the latest are picked.
        turns = [dict(row) for row in db.execute(
            "SELECT id,channel_id AS conversation_id,input,at,provenance,source,burst FROM chat_turns "
            "WHERE guild_id=? AND user_id=? AND audience='server' AND channel_id LIKE 'public:%' AND channel_id<>? "
            "AND response_kind='reply' AND attributed=1 AND at>? ORDER BY id",
            (guild_id, user_id, conversation, since))]
        for turn in turns:  # When the member said it, not when the reply was saved.
            if turn['source']:
                turn['at'] = min(turn['at'], ChatSource.model_validate_json(turn['source']).timestamp().timestamp())
        turns = self._current_turns(db, [turn for turn in turns if turn['at'] > since])
        return [{**{key: turn[key] for key in ('conversation_id', 'input', 'at', 'provenance')},
                 **({'messages': messages_of(turn)} if sources else {})}
                for turn in sorted(turns, key=lambda turn: turn['at'])[-ELSEWHERE_TURNS:]]

    @staticmethod
    def _own_requests(db, guild_id, conversation, user_id):
        """The member's open or recently settled requests, so Fri knows what they're waiting on.

        Only the requester and the owner see request text in the panel, so titles appear only in
        the member's private conversation, and only for requests known to hold just their own words.
        Open requests come first: settled ones never crowd out what the member is still waiting on.
        """
        rows = db.execute("SELECT id,kind,state,created,updated,body,provenance,attributed,source_id FROM jobs "
                          "WHERE guild_id=? AND user_id=? AND (state IN ('awaiting_owner','queued','building','review',"
                          "'approved','deploying') OR updated>?) ORDER BY state IN ('awaiting_owner','queued','building',"
                          "'review','approved','deploying') DESC, updated DESC LIMIT 5",
                          (guild_id, user_id, time.time()-7*86400))
        requests = []
        for row in rows:
            item = {key: row[key] for key in ('id', 'kind', 'state', 'created', 'updated')}
            if row['source_id'].startswith('erased:'):
                # Its text was removed after a privacy change: not the owner's decision, and no title.
                item['withdrawn'] = True
            elif conversation.startswith('private:') and row['attributed'] and row['provenance'] == '[]':
                item['title'] = clean((row['body'] or '').strip().split('\n')[0], 100)
            requests.append(item)
        return requests

    @staticmethod
    def _open_loops(db, guild_id, conversation, user_id, revision, enabled=True):
        """The member's own unfinished things that belong to this conversation, so Fri knows them without a tool.

        Each shows only where the member already sees it: reminders in the DM they were made in, saved work in
        its own conversation, and game-night cards they organized in the channel the card is in. Nothing here
        crosses into another conversation, and nothing holds another member's words or choices. A kind that
        can't show in this conversation is None, so an empty list never reads as "none anywhere". A private /fri
        panel looks like a DM here, so its reminder list is empty, and Fri, which knows a DM from a panel, nulls it.
        """
        kind, _, place = conversation.partition(':')
        reminders = [] if kind == 'private' else None
        game_nights = [] if kind == 'public' else None
        if not enabled:  # Memory off: Fri keeps none of these, and forget-me erased them.
            return {'reminders': reminders, 'saved_work': [], 'game_nights': game_nights}
        from .fri_member_summary import current_writes, held_writes
        from .fri_social_store import ACTIVE, Social
        from .fri_workspace_store import Workspace
        Social.prune(db)
        Workspace.prune(db)
        # What shows here holds nothing of a summary since lapsed: a reminder's text, a draft's title (gene #158). Nor
        # of one held back until it's read again: those are left out meanwhile (HumanMint/fri#355).
        held = set()
        if kind == 'private':
            mine = 'SELECT id FROM fri_reminders WHERE guild_id=? AND user_id=? AND dm_id=?'
            current_writes(db, 'fri_reminder_dependencies', mine, (guild_id, user_id, place), held_back=False)
            held |= held_writes(db, 'fri_reminder_dependencies', mine, (guild_id, user_id, place))
        mine = "SELECT id FROM fri_work WHERE guild_id=? AND user_id=? AND scope=? AND state='open'"
        current_writes(db, 'fri_work_dependencies', mine, (guild_id, user_id, conversation), held_back=False)
        held |= held_writes(db, 'fri_work_dependencies', mine, (guild_id, user_id, conversation))
        now = time.time()
        if kind == 'private':
            # A settled one stays a day from when it settled: delivery stamps lease_until (two minutes on) when it
            # claims and sends, so a late send after an outage doesn't vanish the moment it goes out.
            for row in db.execute(
                    f"SELECT id,body,due,local_time,timezone,state,revision FROM fri_reminders WHERE guild_id=? AND user_id=? "
                    f"AND dm_id=? AND (state IN ({','.join('?'*len(ACTIVE))}) OR (state IN ('sent','failed','uncertain') "
                    f"AND max(due,lease_until)>?)) ORDER BY state IN ({','.join('?'*len(ACTIVE))}) DESC, due LIMIT ?",
                    (guild_id, user_id, place, *ACTIVE, now-LOOP_SETTLED_SECONDS, *ACTIVE, LOOP_ITEMS)):
                if row['id'] in held:
                    continue
                state = row['state']
                # Confirming and delivering both check the privacy revision: a change since then means it never goes out.
                if state in ('pending', 'scheduled', 'claimed') and row['revision'] != revision:
                    state = 'will_not_send'
                reminders.append({'text': row['body'], 'due': row['due'], 'local_time': row['local_time'],
                                  'timezone': row['timezone'], 'state': state})
        saved_work = [{'title': row['title'], 'updated': row['updated']} for row in db.execute(
            "SELECT id,title,updated FROM fri_work WHERE guild_id=? AND user_id=? AND scope=? AND state='open' "
            'ORDER BY updated DESC LIMIT ?', (guild_id, user_id, conversation, LOOP_ITEMS)) if row['id'] not in held]
        if kind == 'public':
            for row in db.execute("SELECT id FROM fri_plans WHERE guild_id=? AND user_id=? AND channel_id=? AND state IN "
                                  "('pending','open','finalized') ORDER BY created DESC", (guild_id, user_id, place)).fetchall():
                plan = Social.plan_row(db, row['id'])
                chosen = plan['slots'][plan['selected']] if plan['state'] == 'finalized' else None
                if (chosen if chosen is not None else max(plan['slots'])) < now-LOOP_UNDERWAY_SECONDS:
                    continue  # It already happened.
                # The card's own counts, which everyone in the channel sees; never who chose what.
                game_nights.append({'title': plan['title'], 'state': plan['state'], 'timezone': plan['timezone'],
                                    'options': plan['slots'], 'available': plan['available'], 'chosen': chosen,
                                    'rsvps': plan['rsvps'] if chosen is not None else None})
        return {'reminders': reminders, 'saved_work': saved_work,
                'game_nights': None if game_nights is None else game_nights[:LOOP_ITEMS]}

    @staticmethod
    def _privacy_state(db, user_id):
        row = db.execute('SELECT revision FROM chat_revisions WHERE user_id=?', (user_id,)).fetchone()
        enabled = db.execute('SELECT enabled FROM personal_preferences WHERE user_id=?', (user_id,)).fetchone()
        return (row[0] if row else 0), (bool(enabled[0]) if enabled else True)

    def _checked_provenance(self, db, speaker, provenance):
        """Fail closed if any referenced member's privacy changed after the reply's context was read."""
        seen = {}
        for item in provenance:
            user, revision = str(item['user_id']), int(item['revision'])
            if user == speaker:
                continue  # The speaker's own revision is already checked for the whole turn.
            if seen.setdefault(user, revision) != revision:
                raise ValueError('Conflicting provenance revisions')
        for user, revision in seen.items():
            if self._privacy_state(db, user) != (revision, True):
                raise Conflict('Someone in that context changed their privacy settings. Ask again for a fresh reply.')
        return [{'user_id': user, 'revision': revision} for user, revision in sorted(seen.items())]

    def _current_turns(self, db, turns):
        """Drop turns derived from members whose privacy revision changed or who turned memory off."""
        kept = []
        for turn in turns:
            turn['provenance'] = json.loads(turn['provenance'] or '[]')
            if all(self._privacy_state(db, s['user_id']) == (s['revision'], True) for s in turn['provenance']):
                kept.append(turn)
            else:
                db.execute('DELETE FROM chat_turns WHERE id=?', (turn['id'],))
        for turn in kept:
            turn.pop('id')  # Provenance stays: replies built on this history inherit it.
        return kept

    def message_sources(self, guild_id, message_ids):
        """Resolve Fri's delivered messages to the members they drew on, for later references.

        A reply that drew on the member's summary is reported only once that summary is checked: one that lapsed with
        nothing pruning it yet goes here, as a read that finds it lapsed drops it, so the reply is a breadcrumb before
        it's reported (gene #120). Only such a reply takes the write lock; any other lookup reads, as before.
        """
        from .fri_member_summary import holding, lapsed
        found = {}
        with self.connection() as db:
            def turn(message_id):
                return db.execute('SELECT user_id,provenance,verbatim,speaker_revision,summary_generation,'
                                  'summary_dependencies,answer_messages_unknown FROM chat_turns WHERE guild_id=? AND reply_message_id=?',
                                  (guild_id, message_id)).fetchone()
            for message_id in message_ids:
                row = turn(message_id)
                if row and summaries(row):
                    if not db.in_transaction:  # The drop and the reads around it, in one go: read again once locked.
                        db.execute('BEGIN IMMEDIATE')
                        row = turn(message_id)
                    # Each summary it drew on, its own or one it may repeat (fri #193). A drop retires it with them.
                    for item in summaries(row) if row else ():
                        if lapsed(db, guild_id, item['user_id']):
                            row = turn(message_id)
                if not row or row['speaker_revision'] is None:
                    continue
                sources = json.loads(row['provenance'] or '[]') + [
                    {'user_id': row['user_id'], 'revision': row['speaker_revision']}]
                if not all(self._privacy_state(db, s['user_id']) == (s['revision'], True) for s in sources):
                    continue  # Includes the original speaker: never relabel an old reply.
                # And the summaries it drew on, for a turn answering it to depend on in turn (fri #193). Any other
                # answer stays as it was. One drawn on a summary held back until it's read again isn't verbatim
                # meanwhile, so Fri neither repeats it nor answers it as said (HumanMint/fri#355), and it says it's
                # held, not retired, so Fri keeps its copy for when that checks out (Sol round 1's S1).
                if row['answer_messages_unknown'] or (summaries(row) and holding(db, guild_id, summaries(row))):
                    found[message_id] = {'verbatim': False, 'held': True, 'provenance': sources}
                    continue
                found[message_id] = {'verbatim': bool(row['verbatim']), 'provenance': sources,
                                     **({'summaries': summaries(row)} if summaries(row) else {})}
        return found

    @staticmethod
    def _erase_jobs(db, rows, text, user=None):
        """Withdraw requests' content: unfinished ones are rejected, history keeps only the shell.

        A running build loses its lease, so the worker can't write its summary back afterwards.
        """
        for row in rows:
            proposal = json.loads(row['proposal']) if row['proposal'] else None
            if proposal:
                proposal['summary'] = text
                proposal.pop('repair_verification', None)
            db.execute('UPDATE jobs SET user_id=COALESCE(?,user_id),body=?,provenance="[]",updated=?,'
                       'source_url="",source_id=?,result="",proposal=?,'
                       'lease=CASE WHEN state="building" THEN NULL ELSE lease END,'
                       'progress=CASE WHEN state="building" THEN NULL ELSE progress END,'
                       'state=CASE WHEN state IN ("awaiting_owner","queued","building","review","approved") '
                       'THEN "rejected" ELSE state END WHERE id=?',
                       (user, text, time.time(), 'erased:' + row['id'], json.dumps(proposal) if proposal else None, row['id']))
            # Its reply to the reporter keeps only that it was told, so it's never told twice (gene #139). A reply
            # still on its way keeps its lease: recording it then finds the report gone and never keeps its link.
            db.execute("UPDATE requester_notices SET message_id='' WHERE job_id=?", (row['id'],))

    @staticmethod
    def advance_revision(db, user_id):
        """Every privacy change (erasure, memory on/off, cleared chats, edited notes) moves the revision.

        Other members' turns, notes, pending questions and requests built from this member's earlier
        words go with it, so nothing derived outlives the change.
        """
        db.execute("DELETE FROM chat_turns WHERE id IN (SELECT t.id FROM chat_turns t, json_each(t.provenance) p "
                   "WHERE json_extract(p.value, '$.user_id')=?)", (user_id,))
        db.execute("DELETE FROM chat_pending WHERE EXISTS (SELECT 1 FROM json_each(chat_pending.body, '$.provenance') p "
                   "WHERE json_extract(p.value, '$.user_id')=?)", (user_id,))
        db.execute("DELETE FROM personal_notes WHERE EXISTS (SELECT 1 FROM json_each(personal_notes.provenance) p "
                   "WHERE json_extract(p.value, '$.user_id')=?)", (user_id,))
        from .fri_reply_checks import erase as erase_reply_findings
        erase_reply_findings(db, user_id)
        from .fri_member_summary import erase as erase_summaries
        erase_summaries(db, user_id)
        Store._erase_jobs(db, db.execute("SELECT j.id,j.proposal FROM jobs j, json_each(j.provenance) p "
                                         "WHERE json_extract(p.value, '$.user_id')=?", (user_id,)).fetchall(),
                          '[Request withdrawn: someone it drew on changed their privacy settings]')
        db.execute('INSERT INTO chat_revisions VALUES (?,1) ON CONFLICT(user_id) '
                   'DO UPDATE SET revision=revision+1', (user_id,))

    def downgrade_turn_provenance(self):
        """Before starting a controller without turn-provenance, which can't erase derived state."""
        with self.connection() as db:
            db.execute('BEGIN IMMEDIATE')
            db.execute("DELETE FROM chat_turns WHERE provenance <> '[]'")
            db.execute("DELETE FROM chat_pending WHERE json_array_length(json_extract(body, '$.provenance')) > 0")
            self._erase_jobs(db, db.execute("SELECT id,proposal FROM jobs WHERE provenance <> '[]'").fetchall(),
                             '[Request withdrawn before a controller downgrade]')
            # The older controller writes summaries positionally.
            db.execute('ALTER TABLE agent_summaries DROP COLUMN revisions')

    @staticmethod
    def downgrade_refusal(db, channels):
        """Why a member-profile downgrade must not run, or None. Reads only, so it can run before a migration."""
        if malformed := [str(c) for c in channels if not re.fullmatch(r'[0-9]{1,25}', str(c))]:
            return 'Channels are Discord channel ids (digits only), not '+', '.join(malformed[:5])+'.'
        try:
            fenced = db.execute("SELECT 1 FROM personal_note_removals WHERE channel_id='server' LIMIT 1").fetchone()
        except sqlite3.OperationalError:  # Older than removals: nothing to keep.
            fenced = None
        if fenced and not channels:
            return ('Profile removals need the configured channels (FRI_CHANNEL_IDS and '
                    'FRI_HISTORY_CHANNEL_IDS, or --channels) to be kept after the downgrade.')
        return None

    def downgrade_member_profiles(self, channels=()):
        with self.connection() as db:
            return self.downgrade_profiles(db, channels)

    @staticmethod
    def downgrade_profiles(db, channels):
        """Before starting a controller without member profiles, which could neither show nor edit them.

        An older controller checks removal fences only in the conversation it writes to, so each profile
        removal is copied to every public conversation it could learn into: the channels given (the
        configured chat and learning channels) and every one this database knows. A removed preference
        stays removed. Without the channels a channel never learned in yet would be missed, so it refuses.
        It changes the database as it is and never migrates it, so it composes with other downgrades.
        False when the database never had member profiles.
        """
        db.execute('BEGIN IMMEDIATE')
        if refusal := Store.downgrade_refusal(db, channels):
            raise ValueError(refusal)
        if 'audience' not in {row[1] for row in db.execute('PRAGMA table_info(chat_turns)')}:
            return False
        known = {row[0] for row in db.execute(
            "SELECT channel_id FROM personal_notes UNION SELECT channel_id FROM personal_note_removals "
            "UNION SELECT channel_id FROM chat_turns UNION SELECT 'public:'||channel_id FROM agent_summaries")}
        from .fri_agent_store import AgentStore
        known |= {'public:'+str(c) for c in [*channels, *AgentStore.get(db, 'cursors', {})]}
        known = sorted(c for c in known if re.fullmatch(r'public:[0-9]{1,25}', c))
        fences = db.execute("SELECT guild_id,user_id,digest,at FROM personal_note_removals "
                            "WHERE channel_id='server'").fetchall()
        for guild, user, digest, at in fences:
            for conversation in known:
                db.execute('INSERT INTO personal_note_removals VALUES (?,?,?,?,?) '
                           'ON CONFLICT(guild_id,channel_id,user_id,digest) '
                           'DO UPDATE SET at=max(at,excluded.at)', (guild, conversation, user, digest, at))
        db.execute("DELETE FROM personal_notes WHERE channel_id='server'")
        db.execute("DELETE FROM personal_note_removals WHERE channel_id='server'")
        # An older controller ignores the audience, so these stay in the conversation they were said in.
        db.execute("UPDATE chat_turns SET audience='conversation'")
        return True

    def check_chat(self, user_id, revision, provenance=(), *, guild_id=None, messages=(), summary_generation=None,
                   summary_dependencies=(), drew_on=(), conversation_id=None, source=None, burst=(), parent=None):
        """The save's privacy fence without writing: run before a reply is delivered.

        messages: the Discord messages the turn answers (its own and its burst's). One its author withdrew since stops
        the reply (gene #90). summary_generation: the member summary's the turn drew on, if it did (gene #91).
        summary_dependencies: other members' summaries it may repeat through Fri's earlier replies (fri #193).
        drew_on: the other messages its model requests carried. One deleted since stops it too (gene #141).
        conversation_id, source, burst, parent: where the turn was said, and the channel a thread is under. A channel
        or thread deleted since stops it too (HumanMint/fri#358).
        """
        with self.connection() as db:
            if summary_generation is not None or summary_dependencies:  # A lapsed summary goes here, in one go.
                db.execute('BEGIN IMMEDIATE')
            if self._privacy_state(db, user_id)[0] != revision:
                raise Conflict('This conversation was cleared while Fri was replying. Start again.')
            self._checked_provenance(db, user_id, provenance)
            from .fri_channel_withdrawal import turn_withdrawn
            if (self.taken_back(db, guild_id, user_id, messages) or
                    self.deleted_anywhere(db, guild_id, [*messages, *drew_on]) or
                    turn_withdrawn(db, guild_id, conversation_id, source, burst, parent)):
                raise Conflict(WITHDRAWN)
            self._summary_unchanged(db, guild_id, user_id, summary_generation)
            self._dependencies_unchanged(db, guild_id, summary_dependencies)
            return {'ok': True}

    @staticmethod
    def taken_back(db, guild_id, user_id, messages):
        """Whether Fri withdrew any of these messages of the member's, edited or deleted, within the week (gene #90)."""
        messages = sorted({str(message) for message in messages if message})
        return bool(messages) and bool(db.execute(
            f'SELECT 1 FROM chat_turn_withdrawals WHERE guild_id=? AND user_id=? '
            f'AND message_id IN ({",".join("?"*len(messages))})', (guild_id, user_id, *messages)).fetchone())

    @staticmethod
    def deleted_anywhere(db, guild_id, messages):
        """Whether any of these messages, whoever wrote them, was deleted within the week: a Discord ID names one
        message, so its author needn't be known (gene #141). An edit doesn't count (gene #150). Nor need anything have
        held it when it was deleted (gene #149)."""
        messages = sorted({str(message) for message in messages if message})
        chunks = [messages[i:i+500] for i in range(0, len(messages), 500)]
        since = time.time()-WITHDRAWN_SECONDS
        return any(db.execute(
            f'SELECT 1 FROM chat_turn_deletions WHERE guild_id=? AND message_id IN ({",".join("?"*len(chunk))})',
            (guild_id, *chunk)).fetchone() for chunk in chunks) or any(db.execute(
            f'SELECT 1 FROM chat_message_fences WHERE guild_id=? AND deleted=1 AND at>=? AND '
            f'message_id IN ({",".join("?"*len(chunk))})', (guild_id, since, *chunk)).fetchone() for chunk in chunks)

    @staticmethod
    def withdrawn_during(db, guild_id, messages, since):
        """Whether any of these messages was withdrawn by its ID alone, edited or deleted, at or after `since` (a
        learning batch's claim) while nothing stored held it (gene #149): that batch read it before."""
        messages = sorted({str(message) for message in messages if message})
        return bool(messages) and bool(db.execute(
            f'SELECT 1 FROM chat_message_fences WHERE guild_id=? AND at>=? AND at>=? '
            f'AND message_id IN ({",".join("?"*len(messages))})',
            (guild_id, since, time.time()-WITHDRAWN_SECONDS, *messages)).fetchone())

    @staticmethod
    def _summary_unchanged(db, guild_id, user_id, summary_generation):
        """A turn that drew on the member's summary fails closed once a withdrawal dropped it (gene #91), or once it
        lapsed: one that expired with nothing pruning it yet goes here, as a read that finds it lapsed drops it, so
        its generation moves before it's compared (gene #113). A turn that says nothing, from an older Fri or one that
        drew on none, is checked as before. While the summary is held back until it's read again, the turn is refused
        too, though nothing is retired: what it copied may not stand (HumanMint/fri#355)."""
        from .fri_member_summary import generation, held, lapsed
        if summary_generation is None:
            return
        if lapsed(db, guild_id, user_id):
            db.commit()  # It stays gone, and its replies retired, though the refusal undoes the rest.
            raise Conflict(SUMMARY_CHANGED)
        if generation(db, guild_id, user_id) != summary_generation or held(db, guild_id, user_id):
            raise Conflict(SUMMARY_CHANGED)

    @staticmethod
    def _dependencies_unchanged(db, guild_id, dependencies):
        """A turn that may repeat another reply of Fri's drawn on a member's summary fails closed once that summary went
        or lapsed, as one drawing on the member's own does (fri #193), or while it's held back (HumanMint/fri#355). The
        refusal names nobody."""
        from .fri_member_summary import generation, held, lapsed
        for item in dependencies:
            if lapsed(db, guild_id, item['user_id']):
                db.commit()  # As for the member's own (see _summary_unchanged).
                raise Conflict(DEPENDENCY_CHANGED)
            if (generation(db, guild_id, item['user_id']) != item['generation'] or
                    held(db, guild_id, item['user_id'])):
                raise Conflict(DEPENDENCY_CHANGED)

    def check_authors(self, authors):
        """Attention's last privacy check before its model call (fri #84): every author it is about to send still
        allows it, at the revision their words were read under. Read under the write lock, so no erasure lands
        between two authors' reads; the refusal names nobody."""
        if not authors:
            return {'ok': True}
        with self.connection() as db:
            db.execute('BEGIN IMMEDIATE')
            for item in authors:
                if self._privacy_state(db, str(item['user_id'])) != (int(item['revision']), True):
                    raise Conflict('Someone in that conversation changed their privacy settings.')
            return {'ok': True}

    def save_chat(self, guild_id, channel_id, user_id, revision, text, reply, model, effort,
                  input_tokens=None, output_tokens=None, notes=(), source=None, web_receipt=None, clarification=None,
                  *, response_kind='reply', reaction=None, allow_closing=False, burst=(), provenance=None,
                  reply_message_id=None, verbatim=False, audience='conversation', summary_generation=None,
                  summary_dependencies=(), drew_on=(), carried_answers=(), parent=None, followup_source_version=None):
        # None: a legacy companion that doesn't track sources. A list, even empty, is complete attribution.
        attributed = provenance is not None
        if audience not in ('server', 'conversation') or (audience == 'server' and not channel_id.startswith('public:')):
            raise ValueError('Only an everyone-readable server conversation can reach the member profile')
        if audience == 'server' and not attributed:
            raise ValueError('A turn that reaches the member profile needs to say whose words it drew on')
        from .fri_responses import validate_response
        validate_response(response_kind, reply, reaction, notes=notes)
        if allow_closing and (response_kind != 'reply' or clarification):
            raise ValueError('Only completed text can allow a closing shortcut')
        source = ChatSource.model_validate(source).check(guild_id, channel_id, user_id) if source else None
        from .fri_conversation import checked_burst
        burst = checked_burst(burst, source, text) if burst else []
        if response_kind != 'reply' and (not source or source.kind != 'discord_message' or
                web_receipt or clarification or not -5 <= time.time()-source.timestamp().timestamp() <= 300):
            raise ValueError('Acknowledgments need a fresh message and cannot complete tools')
        if web_receipt:
            from .fri_research import ResearchReceipt
            web_receipt = ResearchReceipt.model_validate(web_receipt).model_dump()
        # The notes it may keep are read from the message alone, before the write lock is taken, so a long message
        # holds no other write up while it's read (gene #203). What the database says about them is checked inside.
        checked = [personal_note(candidate, text) for candidate in list(notes)[:3]]
        with self.connection() as db:
            db.execute('BEGIN IMMEDIATE')
            current = db.execute('SELECT revision FROM chat_revisions WHERE user_id=?', (user_id,)).fetchone()
            if revision != (current[0] if current else 0):
                raise Conflict('This conversation was cleared while Fri was replying. Start again.')
            provenance = self._checked_provenance(db, user_id, provenance or ())
            self._summary_unchanged(db, guild_id, user_id, summary_generation)
            self._dependencies_unchanged(db, guild_id, summary_dependencies)
            from .fri_pending import read as read_pending
            from .fri_pending import save as save_pending
            if response_kind != 'reply' and read_pending(db, guild_id, channel_id, user_id, revision):
                raise Conflict('An outstanding request needs a response, not an acknowledgment')
            if web_receipt:
                from .fri_research import authorized_receipt
                from .web_policy import public_query
                if not (public_query(web_receipt['query'], text) or authorized_receipt(db, guild_id,
                        channel_id, user_id, revision, source, web_receipt['query'])):
                    raise ValueError('Research has no matching public request for this turn')
            from .fri_research import distinct, permit_sources
            permitted = permit_sources(db, guild_id, channel_id, user_id, source.id) if source else []
            if source:
                for table in ('web_requests', 'web_request_sources'):
                    db.execute(f'DELETE FROM {table} WHERE guild_id=? AND channel_id=? AND user_id=? AND source_id=?',
                               (guild_id, channel_id, user_id, source.id))
            # Words sent before the member removed a note seen here, or before they last turned memory off, answered
            # after it (a queued message), can't bring them back: like memory off, the turn keeps nothing, and says
            # so (HumanMint/fri#331). Nor can a message of theirs withdrawn before this save landed (gene #90): its
            # exchange went, and this would be it again.
            from .fri_memory_store import before_erasure, predates
            first = ChatSource.model_validate(burst[0]['source']) if burst else source  # A burst's earliest.
            own = [*([source.id] if source else []), *(row['source']['id'] for row in burst)]
            fenced = self.taken_back(db, guild_id, user_id, own) or self.deleted_anywhere(db, guild_id, own)
            # Nor one said in a channel or thread deleted since (HumanMint/fri#358): every message of it is.
            from .fri_channel_withdrawal import turn_withdrawn
            fenced = fenced or turn_withdrawn(db, guild_id, channel_id, source and source.model_dump(), burst, parent)
            # Nor one whose model request carried a message deleted by now (gene #141): its reply may repeat it, so
            # it keeps nothing, though the member's own message stands, so it settles what was pending as usual.
            from .saved_answers import ancestors, inherited_messages
            answer_ancestors = ancestors(db, guild_id, carried_answers)
            inherited, ancestry_unknown = inherited_messages(db, guild_id, carried_answers)
            stale = (answer_ancestors is None or fenced or self.deleted_anywhere(db, guild_id, [*drew_on, *inherited]) or
                     predates(db, guild_id, channel_id, user_id, first))
            # One from before memory was last turned off keeps no exchange or note either (HumanMint/fri#331), and,
            # with memory on again, leaves no question pending: that would carry its words to the member's next turn
            # (HumanMint/fri#337). While memory is still off, its question is pending as any turn's is then, as before.
            erased = before_erasure(db, user_id, first)
            back_on = erased and self._privacy_state(db, user_id)[1]  # Memory on again since.
            # A withdrawn message's late save leaves what's pending as it is: a newer turn may have left a question.
            if response_kind == 'reply' and not fenced:
                save_pending(db, guild_id, channel_id, user_id, revision, text, source,
                             None if stale or back_on or ancestry_unknown else clarification, provenance if attributed else None)
            profile = self._personal_context(db, guild_id, channel_id, user_id)
            if not profile['enabled'] or stale or erased:
                return {'ok': True, 'first_memory': False, 'kept': False}
            if web_receipt:
                # Every message of theirs it came from, so it goes when one is withdrawn: this turn's and its burst's,
                # and those its permit was taken from (an earlier one it looked again at, or whose question it answered).
                db.execute('INSERT INTO web_research(guild_id,user_id,channel_id,created,receipt,sources) '
                           'VALUES (?,?,?,?,?,?)', (guild_id, user_id, channel_id, time.time(),
                                                    json.dumps(web_receipt), json.dumps(distinct([*own, *permitted]))))
                db.execute('DELETE FROM web_research WHERE guild_id=? AND user_id=? AND channel_id=? '
                           'AND id NOT IN (SELECT id FROM web_research WHERE guild_id=? AND user_id=? AND channel_id=? ORDER BY id DESC LIMIT 3)',
                           (guild_id, user_id, channel_id, guild_id, user_id, channel_id))
            from .fri_memory_store import SERVER, limit
            from .fri_memory_store import save as save_note
            scope = SERVER if audience == 'server' else channel_id
            first, fresh = {}, set()  # Whether each scope had no notes before this turn; those it gave a first.
            def learned(evidence):
                """The message whose words hold the note's, the newest that does: in a burst, not the others,
                which say something else (gene #141). [] when no message of Discord's said it; None, unknown."""
                if not source:
                    return None
                if source.kind != 'discord_message':
                    return []
                saying = [row['source']['id'] for row in burst if evidence in row['text']]
                return [saying[-1] if saying else source.id]
            for note in checked:
                if not note:
                    continue
                # What a member is working on stays where they said it, even in a turn that reaches the profile.
                where = channel_id if note[0] in CONVERSATION_ONLY else scope
                if where not in first:
                    first[where] = not db.execute('SELECT 1 FROM personal_notes WHERE guild_id=? AND channel_id=? '
                                                  'AND user_id=?', (guild_id, where, user_id)).fetchone()
                # With the messages it came from, so it goes when one is withdrawn (gene #141).
                if save_note(db, guild_id, where, user_id, note, time.time(), channel_id if where == SERVER else None,
                             provenance if attributed else None, learned(note[1])) and first[where]:
                    fresh.add(where)
            db.execute('DELETE FROM personal_notes WHERE guild_id=? AND channel_id=? AND user_id=? '
                       'AND id NOT IN (SELECT id FROM personal_notes WHERE guild_id=? AND channel_id=? '
                       'AND user_id=? ORDER BY at DESC LIMIT ?)',
                       (guild_id, scope, user_id, guild_id, scope, user_id, limit(scope)))
            # With the summary generation it drew on: once that moves, the reply keeps only a breadcrumb (fri #172).
            from .fri_member_summary import keep as keep_generation
            if summary_generation is not None:
                keep_generation(db, guild_id, user_id)
            # And those of the other summaries it may repeat (fri #193), so it goes when any of them does.
            dependencies = sorted({(item['user_id'], item['generation']) for item in summary_dependencies})
            for dependency, _ in dependencies:
                keep_generation(db, guild_id, dependency)
            dependencies = json.dumps([{'user_id': user, 'generation': g} for user, g in dependencies]) if dependencies \
                else None
            drawn = sorted({str(message) for message in drew_on} - set(own))  # Its own go with it already.
            inserted = db.execute('INSERT INTO chat_turns(guild_id,channel_id,user_id,input,reply,model,effort,at,'
                       'input_tokens,output_tokens,source,response_kind,reaction,allow_closing,burst,provenance,'
                       'reply_message_id,verbatim,speaker_revision,attributed,audience,summary_generation,'
                       'summary_dependencies,drew_on,answer_messages_unknown) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
                       (guild_id, channel_id, user_id, clean(text, 4000), clean(reply, 3500), model, effort,
                        time.time(), input_tokens, output_tokens, source.model_dump_json() if source else '', response_kind,
                        reaction, allow_closing, json.dumps(burst), json.dumps(provenance), reply_message_id,
                        bool(verbatim), revision, attributed, audience, summary_generation, dependencies,
                        json.dumps(drawn) if drawn else None, ancestry_unknown))
            turn_id = inserted.lastrowid
            db.executemany('INSERT INTO chat_answer_messages VALUES (?,?,?)',
                           [(guild_id, message, turn_id) for message in inherited])
            db.executemany('INSERT INTO chat_answer_ancestors VALUES (?,?,?,?)',
                           [(guild_id, turn_id, answer, depth) for answer, depth in answer_ancestors.items()])
            db.execute('DELETE FROM chat_turns WHERE guild_id=? AND channel_id=? AND user_id=? '
                       'AND id NOT IN (SELECT id FROM chat_turns WHERE guild_id=? AND channel_id=? '
                       'AND user_id=? ORDER BY id DESC LIMIT 6)',
                       (guild_id, channel_id, user_id, guild_id, channel_id, user_id))
            if inserted.rowcount == 1 and source and followup_source_version and not burst and not clarification:
                from .fri_followup_store import capture
                capture(db, turn_id, source, revision, text, followup_source_version, time.time())
            shown = SERVER if SERVER in fresh else channel_id if fresh else scope  # The notice names the wider.
            return {'ok': True, 'first_memory': bool(fresh),
                    'memory_scope': 'server' if shown == SERVER else 'conversation'}

    @staticmethod
    def _personal_context(db, guild_id, channel_id, user_id, profiles=True, origins=False, sources=False):
        """The member's profile and this conversation's own notes: never another conversation's.

        An older Fri (profiles=False) gets only this conversation's notes, within the bounds it was built for.
        origins: each note also says where a profile note was said (see chat_context), for Fri to recheck.
        sources: and the messages it was learned from, None if unknown (see chat_context).
        """
        from .fri_memory_store import HORIZON, SERVER, fences, learned, limit
        db.execute('DELETE FROM personal_notes WHERE at<?', (time.time() - TTL,))
        # A removal that holds no words lasts as long as archive search reaches back, so nothing said
        # before it is learned again; older per-phrase fences go with the notes they fenced.
        wide = fences()
        db.execute(f'DELETE FROM personal_note_removals WHERE at<? AND (at<? OR digest NOT IN ({",".join("?"*len(wide))}))',
                   (time.time() - TTL, time.time() - HORIZON, *wide))
        db.execute('DELETE FROM personal_erasures WHERE at<?', (time.time() - HORIZON,))  # Wordless, so as long.
        db.execute('DELETE FROM personal_erasure_times WHERE at<?', (time.time() - HORIZON,))  # And its Discord time.
        db.execute('DELETE FROM personal_removal_times WHERE at<?', (time.time() - HORIZON,))  # A removal's too.
        # A note learned while other members' words were in view goes when any of them changes their privacy.
        for note_id, provenance in db.execute("SELECT id,provenance FROM personal_notes WHERE guild_id=? AND "
                                              "user_id=? AND provenance<>'[]'", (guild_id, user_id)).fetchall():
            if any(Store._privacy_state(db, s['user_id']) != (s['revision'], True) for s in json.loads(provenance)):
                db.execute('DELETE FROM personal_notes WHERE id=?', (note_id,))
        row = db.execute('SELECT enabled FROM personal_preferences WHERE user_id=?', (user_id,)).fetchone()
        # With profiles, each note says whose words were in view when it was learned: a reply built on it
        # inherits them, as a reply built on an exchange does. An older Fri can't carry that, so it gets
        # only the notes that drew on no one else, or that it can't tell, as it always has. A note of unknown
        # provenance (saved before profiles, or by a turn that didn't say) is a conversation note: it shows
        # only where it was said, and so does a reply built on it, as before.
        return {'enabled': bool(row[0]) if row else True,
                'notes': [{'category': r['category'], 'evidence': r['evidence'],
                           'scope': 'server' if scope == SERVER else 'here',
                           **({'provenance': json.loads(r['provenance'] or '[]')} if profiles else {}),
                           **({'origin': r['origin'] if scope == SERVER else None} if origins else {}),
                           **({'sources': learned(r)} if sources else {})}
                          for scope in ((SERVER, channel_id) if profiles else (channel_id,)) for r in db.execute(
                              'SELECT category,evidence,provenance,origin,sources,sources_at,at FROM personal_notes '
                              'WHERE guild_id=? AND '
                              "channel_id=? AND user_id=? AND (? OR provenance IS NULL OR provenance='[]') "
                              'ORDER BY at DESC LIMIT ?', (guild_id, scope, user_id, profiles, limit(scope)))]}

    def personal_control(self, user_id, action, discord_at=None, margin=0):
        """`discord_at`: when the Discord message or interaction that asked was sent, on Discord's clock, if known: an
        erasure's cutoff for the member's words is that, not Gene's own stamp (HumanMint/fri#337). `margin`: with none,
        how many seconds past Gene's stamp the cutoff is (Red's own deletion, HumanMint/fri#368)."""
        if action not in ('disable', 'enable'):
            raise ValueError('Invalid memory control')
        with self.connection() as db:
            db.execute('BEGIN IMMEDIATE')
            db.execute('INSERT INTO personal_preferences VALUES (?,?) ON CONFLICT(user_id) '
                       'DO UPDATE SET enabled=excluded.enabled', (user_id, action == 'enable'))
            if action == 'disable':
                from .fri_followup_store import erase as erase_followups
                erase_followups(db, user_id)
                from .fri_explore_store import erase
                erase(db, user_id)
                from .fri_workspace_store import erase as erase_workspace
                erase_workspace(db, user_id)
                from .fri_social_store import erase as erase_social
                erase_social(db, user_id)
                db.execute('DELETE FROM web_research WHERE user_id=?', (user_id,))
                db.execute('DELETE FROM personal_notes WHERE user_id=?', (user_id,))
                # Their removals' latest cutoff first, which the erasure's keeps (Sol round 2 of #213): a request that
                # arrives late, dated before a removal, mustn't let what was said before that removal back.
                removals = db.execute('SELECT max(at) FROM personal_note_removals WHERE user_id=?',
                                      (user_id,)).fetchone()[0]
                from .fri_memory_store import removals_on_discord
                removals_discord = removals_on_discord(db, user_id)  # And on Discord's clock (HumanMint/fri#368).
                db.execute('DELETE FROM personal_note_removals WHERE user_id=?', (user_id,))
                db.execute('DELETE FROM personal_removal_times WHERE user_id=?', (user_id,))
                # Their removals went with the rest, so what's kept instead is when: no words, their ID and a time,
                # a cutoff for everything they said before it once memory is on again (HumanMint/fri#321), with when
                # they asked on Discord's clock, if known (HumanMint/fri#337).
                from .fri_memory_store import record_erasure
                record_erasure(db, user_id, time.time(), discord_at, removals, removals_discord, margin)
                # The floor the database kept as they went (HumanMint/gene#219) is in the erasure now.
                db.execute('DELETE FROM personal_cutoff_floors WHERE user_id=?', (user_id,))
                # Their deletions first, while their fences still say which messages were theirs (gene #145).
                db.execute('DELETE FROM chat_turn_deletions WHERE user_id=? OR EXISTS (SELECT 1 FROM chat_turn_withdrawals '
                           'w WHERE w.user_id=? AND w.guild_id=chat_turn_deletions.guild_id AND '
                           'w.message_id=chat_turn_deletions.message_id)', (user_id, user_id))
                db.execute('DELETE FROM chat_turn_withdrawals WHERE user_id=?', (user_id,))
                db.execute('DELETE FROM chat_message_fences WHERE user_id=?', (user_id,))  # Gene #149.
                db.execute('DELETE FROM chat_turns WHERE user_id=?', (user_id,))
                db.execute('DELETE FROM chat_pending WHERE user_id=?', (user_id,))
                db.execute('DELETE FROM web_requests WHERE user_id=?', (user_id,))
                db.execute('DELETE FROM web_request_sources WHERE user_id=?', (user_id,))
                db.execute("UPDATE gene_controls SET user_id='deleted',payload='{}',state='cancelled',result='{}' WHERE user_id=?", (user_id,))
                for row in db.execute('SELECT channel_id,authors FROM agent_summaries').fetchall():
                    if user_id in json.loads(row['authors']):
                        db.execute('DELETE FROM agent_summaries WHERE channel_id=?', (row['channel_id'],))
                # Reports can derive from several people. Remove pending/retained copies
                # conservatively; already delivered Discord messages are separate.
                db.execute('DELETE FROM agent_reports')
            # Invalidate even an in-flight reply that began before memory was toggled.
            self.advance_revision(db, user_id)

    def downgrade_followups(self):
        """Purge follow-up data transactionally before an older controller opens this database."""
        from .fri_followup_store import purge
        with self.connection() as db:
            db.execute('BEGIN IMMEDIATE')
            purge(db)

    def clear_chats(self, user_id):
        with self.connection() as db:
            db.execute('BEGIN IMMEDIATE')
            db.execute('DELETE FROM web_research WHERE user_id=?', (user_id,))
            db.execute('DELETE FROM chat_turns WHERE user_id=?', (user_id,))
            for row in db.execute('SELECT channel_id,authors FROM agent_summaries').fetchall():
                if user_id in json.loads(row['authors']):
                    db.execute('DELETE FROM agent_summaries WHERE channel_id=?', (row['channel_id'],))
            # Learning reports can quote several members; remove retained and queued copies, as disable does.
            db.execute('DELETE FROM agent_reports')
            db.execute('DELETE FROM chat_pending WHERE user_id=?', (user_id,))
            db.execute('DELETE FROM web_requests WHERE user_id=?', (user_id,))
            db.execute('DELETE FROM web_request_sources WHERE user_id=?', (user_id,))
            db.execute("UPDATE gene_controls SET user_id='deleted',payload='{}',state='cancelled',result='{}' WHERE user_id=?", (user_id,))
            self.advance_revision(db, user_id)

    def withdraw_turn(self, guild_id, conversation_id, user_id, message_id, *, deleted=False, revision=None):
        """A member's message edited or deleted after Fri saved their exchange with it (fri #129): the exchanges
        holding it go, as erasure removes them, so its old words don't come back as history. Fri's reply goes too,
        since it may repeat them. Only that member's, in that conversation, and a repeat finds nothing. Not a
        privacy change: their revision stays, so replies to their other messages still save. Their summary goes if
        it may have read the message (gene #83), and so does a note learned from it (gene #141). Other members'
        summaries that drew on it stay (fri #101). deleted: it was deleted, not edited, so other members' replies whose
        model request carried it, or Fri's reply to it, keep only a breadcrumb too (gene #141; an edit leaves them, as
        before, gene #150). A fence holding only the message's id keeps a save still on its way, or a learning batch
        reading it, from bringing it back (gene #90). revision: the member's privacy revision when the exchange was
        saved, from a Fri that knows it; once it moved (a "forget me", say), or with memory off, nothing new about them
        is written, as a late save under it is refused anyway, though anything still holding the message goes."""
        with self.connection() as db:
            db.execute('BEGIN IMMEDIATE')
            return {'ok': True, 'removed': self._withdraw_turn(db, guild_id, conversation_id, user_id, message_id,
                                                               deleted=deleted, revision=revision)}

    @staticmethod
    def _withdraw_turn(db, guild_id, conversation_id, user_id, message_id, *, deleted=False, revision=None):
        now = time.time()
        db.execute('DELETE FROM chat_turn_withdrawals WHERE at<?', (now-WITHDRAWN_SECONDS,))
        db.execute('DELETE FROM chat_turn_deletions WHERE at<?', (now-WITHDRAWN_SECONDS,))
        current, enabled = Store._privacy_state(db, user_id)
        recorded = enabled and revision in (None, current)  # Else erased or changed since: no trace of them again.
        if recorded:
            db.execute('INSERT INTO chat_turn_withdrawals VALUES (?,?,?,?) ON CONFLICT(guild_id,user_id,message_id) '
                       'DO UPDATE SET at=excluded.at', (guild_id, user_id, message_id, now))
        turns = db.execute(
            "SELECT id,json_extract(NULLIF(source,''),'$.id') AS source_id,at,input,burst,reply_message_id,answer_key "
            "FROM chat_turns WHERE guild_id=? "
            "AND channel_id=? AND user_id=? AND (json_extract(NULLIF(source,''),'$.id')=? OR EXISTS (SELECT 1 "
            "FROM json_each(chat_turns.burst) b WHERE json_extract(b.value,'$.source.id')=?))",
            (guild_id, conversation_id, user_id, message_id, message_id)).fetchall()
        db.executemany('DELETE FROM chat_turns WHERE id=?', [(turn['id'],) for turn in turns])
        # A question it left open, and the research it permitted, go with it. A burst's are its final message's
        # (gene #84).
        sources = sorted({message_id, *(turn['source_id'] for turn in turns if turn['source_id'])})
        marks = ','.join('?'*len(sources))
        db.execute(f'DELETE FROM chat_pending WHERE guild_id=? AND conversation_id=? AND user_id=? '
                   f'AND source_id IN ({marks})', (guild_id, conversation_id, user_id, *sources))
        db.execute(f'DELETE FROM web_requests WHERE guild_id=? AND channel_id=? AND user_id=? '
                   f'AND source_id IN ({marks})', (guild_id, conversation_id, user_id, *sources))
        # And research that came from it, by ID: a receipt saved from it, and a permit asked by it or taken from it.
        from .fri_research import withdraw as withdraw_research
        withdraw_research(db, guild_id, sources, user_id)
        Store._withdraw_notes(db, guild_id, user_id, conversation_id, message_id)
        from .fri_learning_sources import withdraw as withdraw_learning
        # A learning report, channel summary or archive observation that read it (gene #244), said in this
        # conversation: a public channel's, or none that learning reads (a DM).
        withdraw_learning(db, [message_id], said_in=conversation_id[7:] if conversation_id.startswith('public:') else '')
        if deleted:  # Others' replies that carried it, or Fri's reply to it, which may repeat it.
            if recorded:
                Store._deleted(db, guild_id, message_id, now, user_id, current)
            Store._retire_drawn(db, guild_id, [message_id, *(turn['reply_message_id'] or turn['answer_key'] for turn in turns)])
        from .fri_member_summary import withdrawn
        withdrawn(db, guild_id, user_id, conversation_id, message_id, [turn['at'] for turn in turns])
        return len(turns)

    @staticmethod
    def _deleted(db, guild_id, message, now, user, revision):
        """A deletion of the member's message, by its ID, their ID and their privacy revision now (never words): a save
        landing later of a reply that carried it keeps nothing (see deleted_anywhere), as one of the message's own
        exchange does after its fence. Their "forget me" takes it (see personal_control), and a start drops it once
        their revision moved (see _settle_withdrawals). A deletion whose author isn't known keeps no record: the replies
        that carried it retire there and then (see _retire_drawn)."""
        db.execute('INSERT INTO chat_turn_deletions(guild_id,message_id,at,user_id,revision) VALUES (?,?,?,?,?) '
                   'ON CONFLICT(guild_id,message_id) DO UPDATE SET at=excluded.at,user_id=excluded.user_id,'
                   'revision=excluded.revision', (guild_id, str(message), now, user, revision))

    @staticmethod
    def _withdraw_notes(db, guild_id, user_id, conversation_id, message_id):
        """The member's notes learned from a withdrawn message go, wherever they show (gene #141). Only notes whose
        recorded messages are current name it: one whose messages are unknown (saved before notes named them) or stale
        (an older controller learned it again since, maybe from another message) can't be traced to this one, so it
        stays, as on main, rather than risk deleting a note another message still says (gene #145 round 4)."""
        from .fri_memory_store import CURRENT
        db.execute(f'DELETE FROM personal_notes WHERE guild_id=? AND user_id=? AND {CURRENT} AND instr(sources,?)>0',
                   (guild_id, user_id, json.dumps(str(message_id))))

    @staticmethod
    def _carrying(db, guild_id, messages):
        """Saved turns reached through exact, indexed message IDs or saved-answer IDs."""
        messages = {str(message) for message in messages if message}
        rows, seen = [], set()
        for message in sorted(messages):
            for row in db.execute('SELECT t.id,t.user_id,t.reply_message_id,t.answer_key,'
                                  "json_extract(NULLIF(t.source,''),'$.id') AS source_id "
                                  'FROM chat_drawn_messages d JOIN chat_turns t ON t.id=d.turn_id '
                                  'WHERE d.guild_id=? AND d.message_id=?', (guild_id, message)):
                if row['id'] not in seen:
                    seen.add(row['id'])
                    rows.append(row)
        for message in sorted(messages):
            for row in db.execute('SELECT t.id,t.user_id,t.reply_message_id,t.answer_key,'
                                  "json_extract(NULLIF(t.source,''),'$.id') AS source_id "
                                  'FROM chat_answer_ancestors a JOIN chat_turns t ON t.id=a.turn_id '
                                  'WHERE a.guild_id=? AND a.answer_id=?', (guild_id, message)):
                if row['id'] not in seen:
                    seen.add(row['id'])
                    rows.append(row)
        for message in sorted(messages):
            for row in db.execute('SELECT t.id,t.user_id,t.reply_message_id,t.answer_key,'
                                  "json_extract(NULLIF(t.source,''),'$.id') AS source_id "
                                  'FROM chat_answer_messages a JOIN chat_turns t ON t.id=a.turn_id '
                                  'WHERE a.guild_id=? AND a.message_id=?', (guild_id, message)):
                if row['id'] not in seen:
                    seen.add(row['id'])
                    rows.append(row)
        return rows

    @staticmethod
    def _retire_drawn(db, guild_id, messages):
        """Saved replies whose model request carried one of these deleted messages keep a breadcrumb, not their words,
        as a reply drawn on a withdrawn summary does (gene #141): whoever's they are, in any conversation. Then so do
        those that carried Fri's reply in one of them, and so on. Not verbatim, so a reference to it fails closed, and
        a question it left goes. The member's own words stay."""
        found, asked = {str(message) for message in messages if message}, set()
        retired = set()
        while found-asked:
            batch = sorted(found-asked)
            asked |= found
            rows = Store._carrying(db, guild_id, batch)
            for row in rows:
                if row['id'] in retired:
                    continue
                retired.add(row['id'])
                db.execute('DELETE FROM chat_pending WHERE guild_id=? AND user_id=? AND source_id=?',
                           (guild_id, row['user_id'], row['source_id']))
                db.execute('UPDATE chat_turns SET reply=?,verbatim=0,summary_generation=NULL,summary_dependencies=NULL,'
                           'drew_on=NULL WHERE id=?', (DRAWN, row['id']))
            found |= {row['reply_message_id'] or row['answer_key'] for row in rows}

    @staticmethod
    def _settle_withdrawals(db):
        """At start: what an older controller left while it ran (a rollback window). It withdrew exchanges, and fenced
        their messages, but kept the notes learned from them: those go now. It doesn't say which were deleted, so the
        replies that carried them stay, as they would have on main (gene #150). One query per fence, each only over
        that member's notes, so the start stays quick however many turns there are."""
        # Deletion records outlive no privacy change of their author's: an older controller's "forget me" moves their
        # revision but leaves this table, so a record under an older revision, or one naming nobody, goes now.
        db.execute('DELETE FROM chat_turn_deletions WHERE user_id IS NULL OR revision IS NULL OR revision IS NOT '
                   'coalesce((SELECT revision FROM chat_revisions r WHERE r.user_id=chat_turn_deletions.user_id), 0)')
        # So do fences by ID that name an author (gene #149); those naming nobody hold only an ID, and expire.
        db.execute('DELETE FROM chat_message_fences WHERE at<? OR (user_id IS NOT NULL AND revision IS NOT '
                   'coalesce((SELECT revision FROM chat_revisions r WHERE r.user_id=chat_message_fences.user_id), 0))',
                   (time.time()-WITHDRAWN_SECONDS,))
        from .fri_memory_store import CURRENT
        from .fri_research import withdraw as withdraw_research
        for guild, user, message in db.execute('SELECT guild_id,user_id,message_id FROM chat_turn_withdrawals').fetchall():
            db.execute(f'DELETE FROM personal_notes WHERE guild_id=? AND user_id=? AND {CURRENT} AND instr(sources,?)>0',
                       (guild, user, json.dumps(str(message))))
            withdraw_research(db, guild, [message], user)  # Research that came from it too: it kept that as well.
        # A deletion it couldn't place (its exchange trimmed) left only a fence by ID.
        for guild, message in db.execute('SELECT guild_id,message_id FROM chat_turn_deletions UNION '
                                         'SELECT guild_id,message_id FROM chat_message_fences WHERE deleted=1').fetchall():
            withdraw_research(db, guild, [message])

    def withdraw_saved(self, guild_id, message_ids, *, deleted=False):
        """Messages edited or deleted that Fri can't place: it knows only the exchanges it saved since it started, so
        one saved before a restart, say, would keep its old words until it expires (fri #174). Each saved exchange
        holding one goes as withdraw_turn takes it, under the member and conversation it was saved with. So does a note
        learned from one, its exchange trimmed since (a note outlasts six exchanges), with a fence so nothing learns it
        again, and, once deleted, a reply that carried one keeps only a breadcrumb (gene #141). A member summary whose
        record of what it read names one goes, and a build in flight whose claim does, whatever else holds the message:
        its exchanges may be trimmed and no note may hold it (gene #249; see fri_member_summary.taken). A summary with
        no such record goes by where and when, under an exchange holding the message, as before. One nothing holds
        costs nobody else their summary: Fri asks about every edit and delete it can't place, and an unrelated one
        shouldn't. A deletion of one still keeps a fence by its ID, and so does an edit while a learning batch reads
        (gene #149; see _fence). Only a call that finds something, a deletion, or an edit during a learning batch takes
        the write lock; the rest read."""
        ids = json.dumps(sorted(set(message_ids)))
        def held(db):
            return db.execute(
                "SELECT DISTINCT t.channel_id,t.user_id,m.value FROM chat_turns t, json_each(?) m WHERE t.guild_id=? "
                "AND (json_extract(NULLIF(t.source,''),'$.id')=m.value OR EXISTS (SELECT 1 FROM json_each(t.burst) b "
                "WHERE json_extract(b.value,'$.source.id')=m.value)) ORDER BY m.value", (ids, guild_id)).fetchall()
        def noted(db):
            from .fri_memory_store import CURRENT
            return [(row['user_id'], message) for message in json.loads(ids) for row in db.execute(
                f'SELECT DISTINCT user_id FROM personal_notes WHERE guild_id=? AND {CURRENT} AND '
                'instr(sources,?)>0 ORDER BY user_id', (guild_id, json.dumps(message)))]
        from .fri_learning_sources import naming
        from .fri_learning_sources import withdraw as withdraw_learning
        from .fri_member_summary import naming as summaries_naming
        from .fri_member_summary import taken as summaries_taken
        from .fri_research import naming as research_naming
        from .fri_research import withdraw as withdraw_research
        with self.connection() as db:
            if not (deleted or self._learning(db) is not None or held(db) or noted(db)
                    or naming(db, json.loads(ids)) or summaries_naming(db, guild_id, json.loads(ids))
                    or research_naming(db, guild_id, json.loads(ids))):
                return {'ok': True, 'removed': 0}
            db.execute('BEGIN IMMEDIATE')  # Read again once locked: a save may have landed in between.
            # A learning report, channel summary or archive observation that read one, whatever else holds it (gene
            # #244). By ID, with no channel to go by: one with no record of what it read is only held back.
            withdraw_learning(db, json.loads(ids))
            summaries_taken(db, guild_id, json.loads(ids))  # And a member summary or a build in flight (gene #249).
            holding = held(db)
            removed = sum(self._withdraw_turn(db, guild_id, conversation, user, message, deleted=deleted)
                          for conversation, user, message in holding)
            placed = {message for _, _, message in holding}  # Fenced under their author already, or not at all.
            now = time.time()
            for user, message in noted(db):  # Its exchange went before: the note alone holds it now.
                placed.add(message)
                db.execute('INSERT INTO chat_turn_withdrawals VALUES (?,?,?,?) ON CONFLICT(guild_id,user_id,message_id) '
                           'DO UPDATE SET at=excluded.at', (guild_id, user, message, now))
                self._withdraw_notes(db, guild_id, user, '', message)
            if deleted:  # Whose a message only replies carried is isn't known here: they retire now.
                self._retire_drawn(db, guild_id, json.loads(ids))
            if deleted or self._learning(db) is not None:
                self._fence(db, guild_id, [message for message in json.loads(ids) if message not in placed], deleted,
                            now)
            # Research that came from one, its exchange trimmed since or not saved yet (a permit in flight). Last: a
            # fence learns a message's author from its permit (see _author).
            withdraw_research(db, guild_id, json.loads(ids))
            return {'ok': True, 'removed': removed}

    @staticmethod
    def _fence(db, guild_id, messages, deleted, now):
        """Messages withdrawn by ID that nothing stored held (gene #149): a save still on its way, or a learning batch
        reading them, keeps nothing from them. Kept as long as a fence, at most MESSAGE_FENCES, by ID, kind and time
        only, never words. Where the controller knows a message's author (see _author), it names them, with their
        privacy revision, so their "forget me" takes it and a start drops it once that moves; a member with memory off, or
        who erased since that turn (its grant or permit holds the revision then), gets none, as nothing new is written
        about them (gene #145). Otherwise it names nobody.
        A deletion stops a save or check of a turn that carried the message, or answers it (see deleted_anywhere). An
        edit stops only a learning batch already reading it (see withdrawn_during), so it's kept only while one is:
        a save of the member's own edited message is Fri answering it again as it reads now, under the same ID, and
        Fri itself withdraws one of the old words landing late (fri #224)."""
        db.execute('DELETE FROM chat_message_fences WHERE at<?', (now-WITHDRAWN_SECONDS,))
        for message in messages:
            user = revision = None
            if (author := Store._author(db, guild_id, message)) is not None:
                revision, enabled = Store._privacy_state(db, author[0])
                if not enabled or author[1] != revision:  # Erased since the turn: nothing about them again.
                    continue
                user = author[0]
            db.execute('INSERT INTO chat_message_fences(guild_id,message_id,at,deleted,user_id,revision) '
                       'VALUES (?,?,?,?,?,?) ON CONFLICT(guild_id,message_id) DO UPDATE SET at=excluded.at,'
                       'deleted=max(chat_message_fences.deleted,excluded.deleted),'
                       'user_id=coalesce(excluded.user_id,chat_message_fences.user_id),'
                       'revision=CASE WHEN excluded.user_id IS NULL THEN chat_message_fences.revision '
                       'ELSE excluded.revision END', (guild_id, str(message), now, int(deleted), user, revision))
        db.execute('DELETE FROM chat_message_fences WHERE rowid IN (SELECT rowid FROM chat_message_fences '
                   'ORDER BY at DESC, rowid DESC LIMIT -1 OFFSET ?)', (MESSAGE_FENCES,))

    @staticmethod
    def _author(db, guild_id, message):
        """Who wrote a message nothing saved holds, and their privacy revision when it was answered, if a turn
        answering it left them here: a ping's grant or a research permit, each made for that message's author at that
        revision. None if neither did."""
        row = db.execute('SELECT user_id,revision FROM mention_grants WHERE guild_id=? AND source_id=? UNION ALL '
                         'SELECT user_id,revision FROM web_requests WHERE guild_id=? AND source_id=? LIMIT 1',
                         (guild_id, str(message), guild_id, str(message))).fetchone()
        return (row[0], row[1]) if row else None

    @staticmethod
    def _learning(db):
        """When the learning batch reading history now was claimed (time.time()), or None if none is."""
        try:
            row = db.execute("SELECT value FROM agent_state WHERE key='learning_claim'").fetchone()
        except sqlite3.OperationalError:  # A store Fri's learning tables were never set up in.
            return None
        claim = json.loads(row[0]) if row else None
        return claim.get('at') if isinstance(claim, dict) else None

    def chat_models(self):
        with self.connection() as db:
            return {'selected': self._setting(db, 'chat_model'),
                    'effort': self._setting(db, 'chat_effort'),
                    'models': [row[0] for row in db.execute('SELECT id FROM chat_models ORDER BY id')],
                    'claude_models': list(CLAUDE_MODELS), 'provider': self._providers(db)['provider']}

    def update_chat_models(self, models):
        if not models or len(models) > 500 or any(not re.fullmatch(r'[A-Za-z0-9_.-]{1,100}', m) for m in models):
            raise ValueError('Invalid subscription model catalog; keeping the previous list')
        with self.connection() as db:
            plan = sorted(set(models) - set(CLAUDE_MODELS))
            if not plan:
                raise ValueError('Invalid subscription model catalog; keeping the previous list')
            db.execute('DELETE FROM chat_models')
            db.executemany('INSERT INTO chat_models VALUES (?)', [(m,) for m in plan])

    def select_chat_model(self, model, effort, actor):
        if effort not in ('low', 'medium', 'high', 'xhigh', 'max'):
            raise ValueError('Choose a supported reasoning effort')
        with self.connection() as db:
            # Plan ids only: an older Fri or a rolled-back Gene sends this to the plan. Claude's pick is claude_chat_model.
            # A catalog saved before this check could still list one.
            if model in CLAUDE_MODELS or not db.execute('SELECT 1 FROM chat_models WHERE id=?', (model,)).fetchone():
                raise Conflict('Refresh the subscription model list and choose an available model')
            db.execute('UPDATE settings SET value=? WHERE key="chat_model"', (model,))
            db.execute('UPDATE settings SET value=? WHERE key="chat_effort"', (effort,))
            self._audit(db, actor, 'chat_model_selected', model, effort)

    def backup(self, destination: Path):
        destination.parent.mkdir(parents=True, exist_ok=True)
        with self.connection() as db, sqlite3.connect(destination) as backup:
            db.backup(backup)
        destination.chmod(0o600)

    def model_state(self):
        with self.connection() as db:
            models = [{**dict(r), 'efforts': json.loads(r['efforts'])} for r in db.execute('SELECT * FROM models')]
            selected = self._setting(db, 'code_model')
            return {'selected': selected, 'effort': self._setting(db, 'code_effort') or 'model default',
                    'models': models, 'selected_available': any(m['id'] == selected for m in models),
                    'refreshed_at': float(self._setting(db, 'models_refreshed_at')),
                    'refresh_pending': float(self._setting(db, 'models_requested_at')) >
                                       float(self._setting(db, 'models_refreshed_at')),
                    'error': self._setting(db, 'models_error')}

    def request_model_refresh(self, actor):
        with self.connection() as db:
            db.execute('UPDATE settings SET value=? WHERE key="models_requested_at"', (str(time.time()),))
            self._audit(db, actor, 'models_refresh_requested')

    def update_models(self, models, error=''):
        with self.connection() as db:
            db.execute('BEGIN IMMEDIATE')
            if error:
                db.execute('UPDATE settings SET value=? WHERE key="models_error"', (clean(error, 500),))
                return
            if not models:
                raise ValueError('The model catalog is empty; keeping the previous list')
            for model in models:
                if not re.fullmatch(r'[A-Za-z0-9_.:/-]{1,100}', model.get('id', '')):
                    raise ValueError('Invalid model ID in catalog')
            db.execute('DELETE FROM models')
            for model in models:
                db.execute('INSERT INTO models VALUES (?,?,?,?)',
                           (model['id'], clean(model['name'], 100), json.dumps(model['efforts']),
                            model['default_effort']))
            db.execute('UPDATE settings SET value=? WHERE key="models_refreshed_at"', (str(time.time()),))
            db.execute('UPDATE settings SET value="" WHERE key="models_error"')
            self._audit(db, 'worker', 'models_refreshed', detail=f'{len(models)} available models')

    def select_model(self, model_id, effort, actor):
        with self.connection() as db:
            db.execute('BEGIN IMMEDIATE')
            model = db.execute('SELECT * FROM models WHERE id=?', (model_id,)).fetchone()
            if not model:
                raise Conflict('Model is not in the available catalog. Refresh the list first')
            if effort and effort not in json.loads(model['efforts']):
                raise ValueError('That reasoning effort is not supported by this model')
            db.execute('UPDATE settings SET value=? WHERE key="code_model"', (model_id,))
            db.execute('UPDATE settings SET value=? WHERE key="code_effort"', (effort,))
            self._audit(db, actor, 'model_selected', model_id, effort or 'model default')
