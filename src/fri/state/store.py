from __future__ import annotations

import calendar
import json
import re
import sqlite3
import threading
import time
import uuid
from contextlib import closing, contextmanager
from functools import cached_property
from pathlib import Path
from types import SimpleNamespace
from weakref import WeakSet, finalize

from . import repair_decisions as decisions
from .fri_agent_store import initialize
from .fri_context import ChatSource
from .fri_memory import CONVERSATION_ONLY, TTL, personal_note
from .privacy import clean
from .repair_policy import FRI_JOBS
from .repair_store import about, live_sha
from .reviews import pending_notice, pending_review, request_reference

SHA = re.compile(r'^[a-f0-9]{40}$')
STALE = 2 * 3600  # A coding worker silent for this long has stopped.
ELSEWHERE_SECONDS = 12 * 3600  # A member's exchanges elsewhere in the server, for picking a topic back up.
ELSEWHERE_TURNS = 2
LOOP_ITEMS = 5  # Of each kind of open loop in a conversation.
LOOP_SETTLED_SECONDS = 86400  # A reminder that went out (or didn't) stays visible for a day.
LOOP_UNDERWAY_SECONDS = 3 * 3600  # A game night stays visible while it's probably still on.
# A withdrawn message's fence: as long as a saved exchange is kept, far longer than any turn holding it still runs.
WITHDRAWN_SECONDS = 7 * 86400
# Claude ids Fri may use, beside the plan's catalog (which a refresh replaces, so these are never stored in it).
CLAUDE_MODELS = ('claude-opus-5-6', 'claude-sonnet-5-6', 'claude-opus-5-5', 'claude-sonnet-5-5', 'claude-haiku-5-5')
PROVIDER_SETTINGS = {'model_provider': ('chatgpt', 'claude'),
                     'claude_chat_model': ('', 'claude-opus-5-6', 'claude-sonnet-5-6',  # '' = the tier map.
                                           'claude-opus-5-5', 'claude-sonnet-5-5')}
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


class Kept(sqlite3.Connection):
    """A connection a thread keeps. It knows its live cursors: one left half read would hold its read position open."""
    cursors = cached_property(lambda self: WeakSet())
    busy, file = True, None  # file: the database it's kept for, if it is.

    def execute(self, *args):
        self.cursors.add(cursor := super().execute(*args))
        return cursor


class Store:
    def __init__(self, path: Path, worker=True):
        self.path, self.worker = path, worker  # worker: a coding worker can reach this controller.
        self.compared = None  # The live release the worker last got to compare its changes with.
        path.parent.mkdir(parents=True, exist_ok=True)
        with closing(self._open()) as db, db:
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
                -- The owner's switch for coding. A release never touches it: it names itself in release_hold.
                INSERT OR IGNORE INTO settings VALUES ('paused', 'true');
                INSERT OR IGNORE INTO settings VALUES ('release_hold', '');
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
                    approved_sha TEXT, kind TEXT NOT NULL DEFAULT 'feature', model TEXT, effort TEXT,
                    intake_approved_by TEXT, intake_approved_ref TEXT, progress TEXT,
                    provenance TEXT NOT NULL DEFAULT '[]', attributed INTEGER NOT NULL DEFAULT 0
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
                    -- AUTOINCREMENT: a removed note's number is never used again, so an old button can't hit another.
                    id INTEGER PRIMARY KEY AUTOINCREMENT, guild_id TEXT NOT NULL, channel_id TEXT NOT NULL,
                    user_id TEXT NOT NULL, category TEXT NOT NULL, evidence TEXT NOT NULL, at REAL NOT NULL,
                    -- Where a profile note was said, shown only to its member.
                    origin TEXT,
                    -- Other members whose words the saving turn drew on: a member's message can quote someone else.
                    -- NULL is unknown: it stays where it was said.
                    provenance TEXT,
                    -- The Discord messages the note was learned from (gene #141), so it goes when one is withdrawn: a
                    -- JSON list, [] for words the member typed in a memory control. NULL is unknown: such a note stays
                    -- when a message is withdrawn (see _withdraw_notes).
                    sources TEXT,
                    -- The note's time when those sources were recorded (gene #145). A note whose time moved since has
                    -- stale sources: it's judged as one of unknown source (see fri_memory_store's CURRENT).
                    sources_at REAL,
                    UNIQUE(guild_id,channel_id,user_id,category,evidence)
                );
                CREATE TABLE IF NOT EXISTS chat_turns (
                    id INTEGER PRIMARY KEY, guild_id TEXT NOT NULL, channel_id TEXT NOT NULL,
                    user_id TEXT NOT NULL, input TEXT NOT NULL, reply TEXT NOT NULL,
                    model TEXT NOT NULL, effort TEXT NOT NULL, at REAL NOT NULL,
                    input_tokens INTEGER, output_tokens INTEGER, source TEXT NOT NULL DEFAULT '',
                    burst TEXT NOT NULL DEFAULT '[]', response_kind TEXT NOT NULL DEFAULT 'reply', reaction TEXT,
                    allow_closing INTEGER NOT NULL DEFAULT 0, provenance TEXT NOT NULL DEFAULT '[]',
                    reply_message_id TEXT, verbatim INTEGER NOT NULL DEFAULT 0, speaker_revision INTEGER,
                    attributed INTEGER NOT NULL DEFAULT 0, audience TEXT NOT NULL DEFAULT 'conversation',
                    summary_generation INTEGER, summary_dependencies TEXT, drew_on TEXT,
                    answer_retired INTEGER NOT NULL DEFAULT 0, answer_messages_unknown INTEGER NOT NULL DEFAULT 0,
                    answer_key TEXT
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
            decisions.initialize(db)
            from .requester_notices import initialize as initialize_requester_notices
            initialize_requester_notices(db)
            from .runtime_state import initialize as initialize_runtime_state
            initialize_runtime_state(db)
            db.execute('CREATE INDEX IF NOT EXISTS jobs_requester ON jobs(guild_id, user_id, updated)')
            # The worker before this one opened no pull request, so nothing could ever release or close its changes.
            db.execute('UPDATE jobs SET state="needs_attention",result=?,updated=? WHERE state IN ("review","approved") '
                       "AND json_extract(proposal,'$.pr') IS NULL",
                       ('this one was built for an older gene. ask again if you still want it.', time.time()))
            from .fri_memory_store import initialize as initialize_personal_notes
            initialize_personal_notes(db)
            from .fri_member_summary import initialize as initialize_summaries
            initialize_summaries(db)
            from .saved_answers import initialize as initialize_answers
            initialize_answers(db)
            from .fri_member_summary import erasure_triggers, expiry_triggers, summary_triggers
            from .fri_member_summary import settle as settle_summaries
            erasure_triggers(db)  # They act on later revision moves, an older controller's too; settling moves none.
            summary_triggers(db)  # And on later summaries going (gene #147); settling takes none.
            expiry_triggers(db)  # And on a summary lapsing under one that doesn't check (gene #176).
            settle_summaries(db)
            self._settle_withdrawals(db)
            from .fri_channel_withdrawal import initialize as initialize_channel_withdrawals
            initialize_channel_withdrawals(db)  # Once every table and column its triggers name exists.
            from .fri_social_store import task_triggers
            task_triggers(db)  # Tasks' own, once everything they name exists: they act for an older controller too.
            from .fri_memory_search import initialize as initialize_memory_search
            initialize_memory_search(db)  # Additive search indexes, lore and self-model: last, over every table.
        path.chmod(0o600)

    def _open(self):
        db = sqlite3.connect(self.path, timeout=30, check_same_thread=False, factory=Kept)  # Another thread may close it.
        db.row_factory = sqlite3.Row
        db.execute('PRAGMA foreign_keys=ON')
        db.execute('PRAGMA synchronous=NORMAL')  # The checkpoint after the last block syncs both files.
        return db

    @cached_property
    def _kept(self):  # Not in __init__, which tests replace. mine: this thread's connection.
        return SimpleNamespace(mine=threading.local(), all=WeakSet(), lock=threading.Lock(), closed=False)

    @contextmanager
    def connection(self):
        """One transaction, on the connection this thread keeps: opening one reads the whole schema. A block inside
        another gets its own, so it never commits or rolls back the outer one. The last to end empties the -wal file,
        as its close did with a connection per call: nothing erased stays there."""
        kept, file = self._kept, (self.path, self.path.exists() and self.path.stat().st_ino)
        with kept.lock:
            db = getattr(kept.mine, 'db', None)
            nested = db is not None and db.busy
            if reuse := not kept.closed and not nested and db is not None and db.file == file:
                db.busy = True
        if not reuse:
            db = self._open()
            if not nested:
                with kept.lock:
                    db.file, kept.mine.db = file, db
                    kept.all.add(db)
                kept.mine.end = end = set()  # Goes with its thread, or once replaced, and closes this then.
                finalize(end, db.close)
        try:
            with db:
                yield db
        except sqlite3.Error:
            db.file = None  # The next call starts afresh.
            raise
        finally:
            for cursor in list(db.cursors):
                cursor.close()
            with kept.lock:
                db.busy = False
                if not any(other.busy for other in kept.all):  # New blocks wait at the lock, as an open did for that close.
                    self._empty_wal(db)
                if kept.closed or db.file is None:
                    db.close()

    def _empty_wal(self, db):
        """Doesn't wait for another process reading. While the file isn't empty, each last block to end tries again."""
        try:
            if Path(f'{self.path}-wal').stat().st_size:
                db.executescript('PRAGMA busy_timeout=0; PRAGMA wal_checkpoint(TRUNCATE); PRAGMA busy_timeout=30000;')
        except (OSError, sqlite3.Error):  # Not the call's failure: what it wrote is committed.
            db.file = None

    def close(self):
        """Closes every kept connection, one in use once its call ends. A later call opens and closes its own."""
        with self._kept.lock:
            self._kept.closed = True
            for db in [db for db in self._kept.all if not db.busy]:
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

    def coding(self, db):
        """'none' without a coding worker, 'off' by the owner's switch, 'waiting' for a release to finish, or 'on'."""
        if not self.worker:
            return 'none'
        if self._setting(db, 'paused') == 'true':
            return 'off'
        return 'waiting' if self._setting(db, 'release_hold') else 'on'

    def status(self):
        with self.connection() as db:
            from .runtime_state import current as runtime_unknown
            return {
                'paused': self._setting(db, 'paused') == 'true',
                'coding': self.coding(db),
                'active_sha': self._setting(db, 'active_sha'),
                'previous_sha': self._setting(db, 'previous_sha'),
                # Set when a failed deployment's restore never proved healthy: active_sha may not be running.
                'runtime_unknown': runtime_unknown(db),
                'model': self._setting(db, 'code_model'),
                'effort': self._setting(db, 'code_effort') or 'model default',
                'chat_model': self._setting(db, 'chat_model'),
                'chat_effort': self._setting(db, 'chat_effort'),
                **self._providers(db),
                'jobs': {r['state']: r['n'] for r in db.execute(
                    'SELECT state, count(*) AS n FROM jobs GROUP BY state')},
                'notes': dict(db.execute('SELECT word,sum(n) FROM personal_note_counts GROUP BY word').fetchall()),
            }

    def prune_expired(self):
        """What reads used to delete as they went: expired rows, once, at start and every few minutes (reads write nothing)."""
        from .fri_agent_store import AgentStore
        from .fri_explore_store import topic_cutoff
        from .fri_learning_sources import expire
        from .fri_member_summary import prune as prune_summaries
        from .fri_memory_store import HORIZON, fences
        from .fri_pending import TTL as PENDING
        from .fri_reply_checks import prune as prune_reply_checks
        from .fri_social_store import Social
        from .fri_workspace_store import Workspace
        now = time.time()
        with self.connection() as db:
            db.execute('BEGIN IMMEDIATE')
            self._expire_jobs(db, now)
            if not AgentStore(self, None).config(db)['learning_enabled']:  # Lessons rest while learning is off: that time isn't unused.
                db.execute('UPDATE fri_lessons SET used=?', (now,))
            for table, column, age in (
                    ('chat_pending', 'created', PENDING), ('chat_turns', 'at', 7 * 86400), ('personal_notes', 'at', TTL),
                    ('personal_erasures', 'at', HORIZON), ('personal_erasure_times', 'at', HORIZON),
                    ('personal_removal_times', 'at', HORIZON), ('web_research', 'created', 86400),
                    ('web_requests', 'created', 600), ('web_request_sources', 'created', 600),
                    ('mention_grants', 'expires', 600), ('chat_turn_withdrawals', 'at', WITHDRAWN_SECONDS),
                    ('chat_turn_deletions', 'at', WITHDRAWN_SECONDS), ('chat_message_fences', 'at', WITHDRAWN_SECONDS),
                    ('agent_summaries', 'at', 2 * 86400), ('gene_controls', 'created', 86400),
                    ('gene_control_origins', 'created', 86400), ('fri_server_lore', 'updated', TTL),
                    ('fri_self_model', 'updated', TTL), ('fri_lessons', 'used', 30 * 86400)):
                db.execute(f'DELETE FROM {table} WHERE {column}<?', (now - age,))
            # A removal that holds no words lasts as long as archive search reaches back; older per-phrase fences go.
            wide = fences()
            db.execute(f'DELETE FROM personal_note_removals WHERE at<? AND (at<? OR digest NOT IN ({",".join("?"*len(wide))}))',
                       (now - TTL, now - HORIZON, *wide))
            db.execute('DELETE FROM agent_sessions WHERE started<? AND until<?', (now - 86400, now))
            db.execute('DELETE FROM fri_explore_notes WHERE learned_at<?', (topic_cutoff(),))
            expire(db, now)  # A report's week, delivered or not (gene #250).
            prune_reply_checks(db)
            prune_summaries(db)
            Social.prune(db)
            Workspace.prune(db)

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
            from .repair_store import why_asked
            db.execute('INSERT INTO jobs(id,guild_id,user_id,source_id,source_url,body,created,updated,state,provenance,'
                       'attributed,result) VALUES (?,?,?,?,?,?,?,?,"awaiting_owner",?,?,?)',
                       (job_id, guild_id, user_id, source_id, source_url, body, now, now, json.dumps(provenance), attributed,
                        why_asked(self, db, source_id, body)))
            self._audit(db, user_id, 'request', job_id)
            return self._job(db.execute('SELECT * FROM jobs WHERE id=?', (job_id,)).fetchone())

    def review_decision(self, job_id, phase, reference, decision, actor):
        with self.connection() as db:
            db.execute('BEGIN IMMEDIATE')
            job = self._job(db.execute('SELECT * FROM jobs WHERE id=?', (job_id,)).fetchone())
            if pending_review(job) != (phase, reference):
                raise Conflict('This review is out of date. Open the current request before deciding')
            if decision == 'reject':
                db.execute('UPDATE jobs SET state="rejected",updated=? WHERE id=?', (time.time(), job_id))
                self._audit(db, actor, 'reject', job_id, phase)
            elif decision == 'approve' and phase == 'intake':
                db.execute('UPDATE jobs SET state="queued",intake_approved_by=?,intake_approved_ref=?,'
                           'result="",updated=? WHERE id=?', (actor, reference, time.time(), job_id))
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
            decisions.settle(self, db)
            now = time.time()
            # A repair its checks handed to the owner is a feature job by then, with no intake approval;
            # repair intake recorded it, so the owner still hears how the release they approved went.
            rows = db.execute('SELECT * FROM jobs WHERE state IN ("awaiting_owner","review") OR (updated>? '
                              'AND (intake_approved_ref IS NOT NULL OR kind IN ("rollback","repair") '
                              'OR id IN (SELECT job_id FROM repair_jobs))) ORDER BY updated',
                              (now - 7 * 86400,)).fetchall()
            for row in rows:
                job = self._job(row)
                current = pending_notice(job, fix := decisions.found(db, job['id']))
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
                # told: this outcome reached the owner before, so an erasure since only edits that message.
                extra = {'fix': fix, 'told': bool(notice and notice['phase'] == phase and notice['delivered'])} if fix else {'bot': 'fri'} if about(db, job['id']) == 'fri' else {}
                return {**extra, 'job': job, 'phase': phase, 'reference': reference, 'lease': lease, 'coding': self.coding(db),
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

    def _expire_jobs(self, db, now):
        """A stopped worker's try ends here, and a report nobody got to goes to the owner."""
        from .repair_store import WAIT, escalate
        # A crashed worker needs an explicit new request; do not run duplicated jobs silently.
        for row in db.execute('SELECT id FROM jobs WHERE state="building" AND heartbeat<?', (now - STALE,)).fetchall():
            db.execute('UPDATE jobs SET state="failed",lease=NULL,progress=NULL,result=?,updated=? WHERE id=?',
                       ('the worker stopped in the middle of it.', now, row[0]))
            self._audit(db, 'controller', 'lease_expired', row[0])
        for row in db.execute('SELECT id FROM jobs WHERE state="queued" AND kind="repair" AND created<?',
                              (now - WAIT,)).fetchall():
            escalate(self, db, row[0], "i didn't get to it within six hours.")

    def _next(self, db, bot):
        """The queued job about that bot a worker may take now: one at a time, none while coding is off or a release runs."""
        if (self.coding(db) != 'on' or not live_sha(db, bot) or
                db.execute('SELECT 1 FROM jobs WHERE state IN ("building","deploying")').fetchone()):
            return None
        return db.execute(f'SELECT * FROM jobs WHERE state="queued" AND (id IN {FRI_JOBS})=? ORDER BY created LIMIT 1',
                          (bot == 'fri',)).fetchone()

    def open_work(self):
        """What the coding worker looks at between jobs: whether one waits, and every change still open on GitHub.
        It closes those of its own that are missing here. An older worker reads only Gene's part."""
        with self.connection() as db:
            self.compared = {bot: live_sha(db, bot) for bot in ('gene', 'fri')}
            offered = [self._job(row) for row in db.execute('SELECT * FROM jobs WHERE state IN '
                '("review","approved","rejected") AND proposal IS NOT NULL ORDER BY updated')]
            work = {bot: {'active_sha': sha, 'claimable': self._next(db, bot) is not None,
                          'jobs': [{'id': job['id'], 'state': job['state'], 'sha': job['proposal']['sha'],
                                    'pr': job['proposal']['pr']} for job in offered if job['proposal'].get('pr') and
                                   not job['proposal'].get('closed') and about(db, job['id']) == bot]}
                    for bot, sha in self.compared.items()}
            return {**work['gene'], 'fri': work['fri']}

    def claim(self, active_sha, bot='gene'):
        from .fri_reply_checks import neutral
        from .repair_policy import REVIEW_EFFORT, REVIEW_MODEL
        from .repair_store import eligible, escalate, names_nobody, record
        with self.connection() as db:
            db.execute('BEGIN IMMEDIATE')
            self._expire_jobs(db, time.time())
            row = self._next(db, bot)
            if row is None or active_sha != live_sha(db, bot):  # The worker compared packages with that one.
                return None
            if (row['kind'] == 'repair' or bot == 'fri') and not eligible(db, dict(row)):
                escalate(self, db, row['id'], 'the report changed since it came in.')
                return None
            if row['kind'] == 'repair' and not names_nobody(row['body']):
                escalate(self, db, row['id'], "it carries someone's own words, so i didn't start by myself.")
                return None
            if row['kind'] != 'repair' and (not row['intake_approved_by'] or row['intake_approved_ref'] != request_reference(dict(row))):
                db.execute('UPDATE jobs SET state="awaiting_owner",intake_approved_by=NULL,'
                           'intake_approved_ref=NULL WHERE id=?', (row['id'],))
                return None
            lease = uuid.uuid4().hex
            db.execute('UPDATE jobs SET state="building",lease=?,heartbeat=?,updated=?,model=?,effort=? WHERE id=?',
                       (lease, time.time(), time.time(), REVIEW_MODEL, REVIEW_EFFORT, row['id']))
            self._audit(db, 'worker', 'claim', row['id'])
            job = self._job(db.execute('SELECT * FROM jobs WHERE id=?', (row['id'],)).fetchone())
            job['cost_micros'] = db.execute('SELECT coalesce(sum(c.cost_micros),0) FROM usage u JOIN usage_cost c '
                                            'ON c.attempt_id=u.attempt_id WHERE u.job_id=?', (job['id'],)).fetchone()[0]
            job['body'], job['bot'] = neutral(job['body'], None), bot
            if job['kind'] == 'repair':
                job['repair'] = record(db, job['id'])
                # What earlier checks found, in the checking agent's words, so a second report of one fault ends early.
                # One that points at a person or a message stays here.
                found = [(other['state'], (other['proposal'] or {}).get('summary') or other['result'])
                    for other in (decisions.shown(db, self._job(row)) for row in db.execute(
                        'SELECT j.* FROM jobs j JOIN repair_jobs r ON r.job_id=j.id WHERE j.id!=? AND j.created>? AND '
                        'j.source_id NOT LIKE "erased:%" AND j.state NOT IN ("queued","building") '
                        f'AND (j.id IN {FRI_JOBS})=? ORDER BY j.created DESC LIMIT 10',
                        (job['id'], time.time() - 14 * 86400, bot == 'fri')))]
                job['recent'] = [{'state': state, 'summary': text} for state, text in found
                                 if text and neutral(text, None) == text]
            return job

    @staticmethod
    def _leased(db, job_id, lease, state='building'):
        row = db.execute('SELECT * FROM jobs WHERE id=?', (job_id,)).fetchone()
        if not row or row['state'] != state or row['lease'] != lease:
            raise Conflict('The job lease or state has changed')
        if state == 'building' and row['heartbeat'] < time.time() - STALE:  # Over, also before the next clean-up says so.
            raise Conflict('This try is over')
        return row

    def heartbeat(self, job_id, lease, progress=''):
        with self.connection() as db:
            self._leased(db, job_id, lease)
            db.execute('UPDATE jobs SET heartbeat=? WHERE id=?', (time.time(), job_id))
            if progress:
                db.execute('UPDATE jobs SET progress=?,updated=? WHERE id=?',
                           (progress, time.time(), job_id))

    # What the worker's answer without a change makes of the job.
    OUTCOMES = {'failed': 'failed', 'needs_attention': 'needs_attention', 'feature': 'awaiting_owner',
                'works_as_designed': 'closed', 'duplicate': 'closed', 'waiting': 'queued'}
    WHY = {'feature': 'new feature, not a bug. ', 'works_as_designed': 'not a bug: ', 'duplicate': 'reported before: '}

    def finish_build(self, job_id, lease, proposal: dict | None, error: str = '', outcome='failed'):
        """A finished change always waits for a yes to its exact commit, whatever the worker sent: the owner's, or since
        2026-12-31 Fri's own to a repair of Gene's live version, where an installer runs."""
        from .repair_policy import checked
        from .repair_store import escalate, marked, record
        with self.connection() as db:
            db.execute('BEGIN IMMEDIATE')
            row = db.execute('SELECT * FROM jobs WHERE id=?', (job_id,)).fetchone()
            if row and row['lease'] == lease and row['state'] != 'building':
                saved = json.loads(row['proposal']) if row['proposal'] else {}
                if not proposal or saved.get('sha') == proposal.get('sha'):
                    return  # Taken before; only the answer was lost.
            row = self._leased(db, job_id, lease)
            if proposal:
                for key in ('sha', 'base_sha'):
                    if not SHA.fullmatch(proposal.get(key, '')):
                        raise ValueError('Proposal must identify complete commit hashes')
                if proposal['sha'] == proposal['base_sha']:
                    raise ValueError('The proposal contains no change')
                if (not proposal.get('tests_passed') or proposal.get('branch') != 'codex/request-' + job_id or
                        type(proposal.get('pr')) is not int or
                        proposal.get('url') != f'https://github.com/HumanMint/{(bot := about(db, job_id))}/pull/{proposal["pr"]}'):
                    raise ValueError('A tested change with its own pull request is required')
                if bot == 'fri' and not marked(proposal):
                    raise ValueError('The notes on this change have the wrong shape')
                if not checked(dict(row), record(db, job_id), proposal):
                    raise ValueError('The evidence for this change is incomplete')
                proposal = {key: value for key, value in proposal.items() if key != 'closed'}  # Only settle_change says so.
            state = 'review' if proposal else self.OUTCOMES[outcome]
            error = '' if proposal or outcome == 'waiting' else self.WHY.get(outcome, '') + error
            # The lease stays: the same answer sent again finds it (above), and nothing else accepts it now.
            db.execute('UPDATE jobs SET state=?,proposal=?,result=?,progress=NULL,updated=? WHERE id=?',
                       (state, json.dumps(proposal) if proposal else None, clean(error), time.time(), job_id))
            self._audit(db, 'worker', 'review' if proposal else outcome, job_id)
            if proposal:
                decisions.start(self, db, self._job(db.execute('SELECT * FROM jobs WHERE id=?', (job_id,)).fetchone()))
            if not proposal and outcome == 'feature':
                escalate(self, db, job_id, error)

    def settle_change(self, job_id, sha, outcome):
        """What became of an answered change on GitHub. It moves no release and adds no `deployments` row, which
        image clean-up reads: a maintainer's release already made it live."""
        with self.connection() as db:
            db.execute('BEGIN IMMEDIATE')
            job = self._job(db.execute('SELECT * FROM jobs WHERE id=?', (job_id,)).fetchone())
            proposal = job['proposal'] or {}
            refused, bot = job['state'] == 'rejected', about(db, job_id)
            live, (who, where) = live_sha(db, bot), ('i', 'me') if bot == 'fri' else ('gene', 'gene')
            if (proposal.get('sha') != sha or outcome == ('live' if refused else 'closed') or
                    not refused and (job['state'] != 'approved' or job['approved_sha'] != sha)):
                raise Conflict('This change is not waiting for that')
            # A release can still go back while it runs, and the worker may have compared with the one before a rollback.
            if outcome == 'live' and (self._setting(db, 'release_hold') or (self.compared or {}).get(bot) != live):
                raise Conflict('The live release may have changed; compare again')
            state = {'live': 'deployed', 'changed': 'needs_attention', 'closed': 'rejected'}[outcome]
            if outcome == 'closed':
                proposal['closed'] = True
            # Live inside a release with other changes: that release is what Fri compares with its own.
            db.execute('UPDATE jobs SET state=?,proposal=?,approved_sha=?,result=?,updated=? WHERE id=?',
                       (state, json.dumps(proposal), live if outcome == 'live' else job['approved_sha'],
                        job['result'] if outcome != 'changed' else
                        "this fix is live, but gene's next version changed the same spot. a maintainer has to add it there "
                        'before the next update.' if not refused and decisions.live(db, job) else
                        f'{who} changed in the meantime, so this fix no longer fits.' if not refused else
                        f'the request was withdrawn, but its change is already in {where}. it stays unless you want it out.'
                        if job['source_id'].startswith('erased:') else
                        f'it was already in {where} when you said no, so a maintainer has to take it out again.',
                        time.time() if outcome != 'closed' else job['updated'], job_id))
            self._audit(db, 'worker', outcome, job_id, sha)

    def approve(self, job_id, sha, actor):
        with self.connection() as db:
            db.execute('BEGIN IMMEDIATE')
            job = self._job(db.execute('SELECT * FROM jobs WHERE id=?', (job_id,)).fetchone())
            if job['state'] != 'review' or not job['proposal']:
                raise Conflict('This request is not awaiting approval')
            if sha != job['proposal']['sha']:
                raise Conflict('Approval must name the exact full commit SHA shown in the proposal')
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
            from .runtime_state import current as runtime_unknown
            unknown = runtime_unknown(db)
            for row in rows:
                job = self._job(row)
                # Nothing proves which release is running, so approved work waits for a maintainer, untouched.
                # A rollback still restores service: it proves its release healthy or puts the last one back.
                if unknown and job['kind'] != 'rollback':
                    continue
                proposal = job['proposal']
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

    def add_usage(self, job_id, lease, attempt_id, model, counters, provider=None, cost_micros=None):
        keys = ('input_tokens', 'cached_input_tokens', 'output_tokens', 'reasoning_output_tokens')
        for key in keys:
            value = counters.get(key)
            if value is not None and (not isinstance(value, int) or isinstance(value, bool) or value < 0):
                raise ValueError('Usage counters must be nonnegative integers or unknown')
        with self.connection() as db:
            self._leased(db, job_id, lease)
            # Each execution gets an attempt id. Retrying the POST cannot double count it.
            db.execute('INSERT OR IGNORE INTO usage VALUES (?,?,?,?,?,?,?,?,?)',
                       (attempt_id, job_id, model, *(counters.get(k) for k in keys),
                        counters.get('turns', 0), time.time()))
            if provider or cost_micros is not None:
                db.execute('INSERT OR IGNORE INTO usage_cost VALUES (?,?,?)',
                           (attempt_id, provider or 'chatgpt', cost_micros))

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
        with self.connection() as db:
            # Contains no user IDs or conversation text; clearing history preserves totals.
            db.execute('INSERT OR IGNORE INTO chat_usage VALUES (?,?,?,?,?,?,?,?,?)',
                       (attempt_id, model, effort, status, time.time(), *(counters.get(k) for k in keys)))
            db.execute('INSERT OR IGNORE INTO agent_usage_roles VALUES (?,?)', (attempt_id, role))
            if provider or cost_micros is not None or failover:
                db.execute('INSERT OR IGNORE INTO chat_usage_cost VALUES (?,?,?,?)',
                           (attempt_id, provider or 'chatgpt', cost_micros, failover and clean(failover, 40)))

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
        return any(str(row[0]) != str(user_id) for query in cls.MESSAGE_AUTHORS
                   for row in db.execute(query, (str(message_id),)))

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

    def chat_context(self, guild_id, channel_id, user_id, summaries=False, sources=False, dependencies=False):
        """summaries: a Fri that knows the member summary, which it alone may pass to its model and recheck.
        An older one never gets it, so it can't reach a model that wasn't told what it is.
        sources: a Fri that keeps what a withdrawn message taught out of its requests until its withdrawal lands (fri
        #215). Each note's messages come beside the notes, never in them (an older Fri passes the notes to its model
        whole), and each exchange elsewhere names its own. Everything else is as it was.
        dependencies: a Fri whose turn depends on what its saved history drew on (fri #216). Each saved exchange whose
        reply drew on a member's summary, the member's own or another's through Fri's earlier replies, names those
        summaries with their generations (`summaries`), as the sources lookup does. Fri's model reads none of it.
        """
        with self.connection() as db:
            profile = self._personal_context(db, guild_id, channel_id, user_id, origins=True, sources=sources)
            # Where each profile note was said, beside the notes rather than in them: an older Fri passes the
            # notes to its model whole. A newer one drops a note said where not everyone can read now (fri #98).
            origins = [note.pop('origin') for note in profile['notes']]
            learned = [note.pop('sources') for note in profile['notes']] if sources else None
            # Before the turns: a summary that lapses as it's read retires the replies that drew on it (fri #172).
            summary = self._member_summary(db, guild_id, user_id) if summaries and profile['enabled'] else None
            revision = self._privacy_state(db, user_id)[0]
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
                'WHERE guild_id=? AND channel_id=? AND user_id=? AND at>=? '
                'ORDER BY id DESC LIMIT 6', (guild_id, channel_id, user_id, time.time() - 7 * 86400))][::-1]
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
            from .fri_memory_search import context_memory
            from .fri_pending import read as read_pending
            pending = read_pending(db, guild_id, channel_id, user_id, revision)
            if pending and self._held_question(db, guild_id, channel_id, user_id, pending):
                pending = None
            return {'pending': pending, 'turns': turns, 'facts': facts, 'revision': revision,
                    'elsewhere': self._elsewhere(db, guild_id, channel_id, user_id, sources)
                    if profile['enabled'] else [],
                    'requests': self._own_requests(db, guild_id, channel_id, user_id) if profile['enabled'] else [],
                    'loops': self._open_loops(db, guild_id, channel_id, user_id, revision, profile['enabled']),
                    'web_research': [json.loads(row[0]) for row in db.execute(
                        'SELECT receipt FROM web_research WHERE guild_id=? AND channel_id=? AND user_id=? AND created>=? '
                        'ORDER BY id DESC LIMIT 3', (guild_id, channel_id, user_id, time.time() - 86400))],
                    'personal_memory': profile, **context_memory(db, guild_id, channel_id, user_id), 'profile_origins': origins,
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
            requests.append(decisions.shown(db, item))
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
        from .fri_social_store import ACTIVE, TASKS_DEP, Social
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

        def settled(table, columns, where, active):
            # What Social.prune would settle or delete is shown as it would be, unwritten; a settled one stays a day.
            lapsed = "state IN ('claimed','sending') AND lease_until<:now"
            active = ','.join(map(repr, active))
            return (f"SELECT * FROM (SELECT {columns},CASE WHEN {lapsed} THEN CASE state WHEN 'sending' THEN 'uncertain' ELSE 'failed' END ELSE state END AS state,"
                    f"CASE WHEN {lapsed} THEN max(expires,lease_until+:settled_for) ELSE expires END AS expires FROM {table} WHERE {where}) "
                    f"WHERE (expires>=:now OR (state IN ('claimed','sending') AND lease_until>=:now)) AND (state IN ({active}) OR "
                    f"(state IN ('sent','failed','uncertain') AND max(due,lease_until)>:settled)) "
                    f"ORDER BY state IN ({active}) DESC, due LIMIT :items")
        if kind == 'private':
            # A settled one stays a day from when it settled: delivery stamps lease_until (two minutes on) when it
            # claims and sends, so a late send after an outage doesn't vanish the moment it goes out. Read only: what
            # Social.prune would settle or delete (prune_expired) is shown as it would be, without writing it.
            for row in db.execute(
                    settled('fri_reminders', 'id,body,due,local_time,timezone,revision,lease_until',
                            "guild_id=:guild AND user_id=:user AND dm_id=:place AND NOT (state='pending' AND created<:stale)", ACTIVE),
                    {'guild': guild_id, 'user': user_id, 'place': place, 'now': now, 'stale': now-900,
                     'settled': now-LOOP_SETTLED_SECONDS, 'settled_for': LOOP_SETTLED_SECONDS, 'items': LOOP_ITEMS}):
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
            'AND expires>=? ORDER BY updated DESC LIMIT ?', (guild_id, user_id, conversation, now, LOOP_ITEMS))
            if row['id'] not in held]
        if kind == 'public':
            for row in db.execute("SELECT id FROM fri_plans WHERE guild_id=? AND user_id=? AND channel_id=? AND state IN "
                                  "('pending','open','finalized') AND expires>=? AND NOT (state='pending' AND created<?) "
                                  "ORDER BY created DESC", (guild_id, user_id, place, now, now-900)).fetchall():
                plan = Social.plan_row(db, row['id'])
                chosen = plan['slots'][plan['selected']] if plan['state'] == 'finalized' else None
                if (chosen if chosen is not None else max(plan['slots'])) < now-LOOP_UNDERWAY_SECONDS:
                    continue  # It already happened.
                # The card's own counts, which everyone in the channel sees; never who chose what.
                game_nights.append({'title': plan['title'], 'state': plan['state'], 'timezone': plan['timezone'],
                                    'options': plan['slots'], 'available': plan['available'], 'chosen': chosen,
                                    'rsvps': plan['rsvps'] if chosen is not None else None})
        # Tasks scheduled from this conversation, read only: a settled one is shown as prune would leave it.
        shown = ('SELECT id FROM fri_tasks WHERE guild_id=? AND user_id=? AND conversation_id=?', (guild_id, user_id, conversation))

        def lost(row):  # The own summary it drew on is gone, replaced or past its 30 days (nothing is written here).
            from .fri_member_summary import TTL, generation
            return row['own_summary_gen'] is not None and not (generation(db, guild_id, user_id) == row['own_summary_gen'] and db.execute(
                'SELECT 1 FROM fri_member_summaries WHERE guild_id=? AND user_id=? AND refreshed>=?', (guild_id, user_id, now-TTL)).fetchone())
        current_writes(db, TASKS_DEP, *shown, held_back=False)
        held = held_writes(db, TASKS_DEP, *shown)
        tasks = [{'id': row['id'], 'kind': row['kind'], 'text': row['body'], 'due': row['due'], 'local_time': row['local_time'], 'timezone': row['timezone'],
                  'state': 'will_not_send' if row['state'] in ('scheduled', 'claimed') and (row['revision'] != revision or lost(row)) else row['state']}
                 for row in db.execute(
                     settled('fri_tasks', 'id,kind,body,due,local_time,timezone,revision,lease_until,own_summary_gen', 'guild_id=:guild AND user_id=:user AND conversation_id=:place',
                             ('scheduled', 'claimed', 'sending')),
                     {'guild': guild_id, 'user': user_id, 'place': conversation, 'now': now, 'settled': now-LOOP_SETTLED_SECONDS,
                      'settled_for': LOOP_SETTLED_SECONDS, 'items': LOOP_ITEMS}) if row['id'] not in held]
        return {'reminders': reminders, 'saved_work': saved_work, **({'tasks': tasks} if tasks else {}),  # Only when any.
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
                proposal.pop('review', None)
                proposal.pop('texts', None)
            db.execute('UPDATE jobs SET user_id=COALESCE(?,user_id),body=?,provenance="[]",updated=?,'
                       'source_url="",source_id=?,result="",proposal=?,'
                       'lease=CASE WHEN state="building" THEN NULL ELSE lease END,'
                       'progress=CASE WHEN state="building" THEN NULL ELSE progress END,'
                       # A fix Fri put live stays approved, so it still reaches main.
                       'state=CASE WHEN state IN ("awaiting_owner","queued","building","review","approved") AND NOT EXISTS '
                       f'(SELECT 1 FROM repair_decisions d WHERE d.job_id=jobs.id AND d.state="live" AND d.job_id NOT IN {FRI_JOBS}) THEN "rejected" ELSE state END WHERE id=?',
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
        from .fri_memory_search import erase as erase_lore
        erase_lore(db, user_id)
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
            f'SELECT 1 FROM chat_turn_withdrawals WHERE guild_id=? AND user_id=? AND at>=? '
            f'AND message_id IN ({",".join("?"*len(messages))})',
            (guild_id, user_id, time.time()-WITHDRAWN_SECONDS, *messages)).fetchone())

    @staticmethod
    def deleted_anywhere(db, guild_id, messages):
        """Whether any of these messages, whoever wrote them, was deleted within the week: a Discord ID names one
        message, so its author needn't be known (gene #141). An edit doesn't count (gene #150). Nor need anything have
        held it when it was deleted (gene #149)."""
        messages = sorted({str(message) for message in messages if message})
        chunks = [messages[i:i+500] for i in range(0, len(messages), 500)]
        since = time.time()-WITHDRAWN_SECONDS
        return any(db.execute(
            f'SELECT 1 FROM chat_turn_deletions WHERE guild_id=? AND at>=? AND message_id IN ({",".join("?"*len(chunk))})',
            (guild_id, since, *chunk)).fetchone() for chunk in chunks) or any(db.execute(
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
        or lapsed, as one drawing on the member's own does (fri #193), or while it's held back (HumanMint/fri#355). No
        summary is a refusal whatever the generation: erasing one takes its count too. The refusal names nobody."""
        from .fri_member_summary import generation, held, lapsed, summary_row
        for item in dependencies:
            if lapsed(db, guild_id, item['user_id']):
                db.commit()  # As for the member's own (see _summary_unchanged).
                raise Conflict(DEPENDENCY_CHANGED)
            if (summary_row(db, guild_id, item['user_id']) is None or held(db, guild_id, item['user_id']) or
                    generation(db, guild_id, item['user_id']) != item['generation']):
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
                  notes=(), source=None, web_receipt=None, clarification=None,
                  *, response_kind='reply', reaction=None, allow_closing=False, burst=(), provenance=None,
                  reply_message_id=None, verbatim=False, audience='conversation', summary_generation=None,
                  summary_dependencies=(), drew_on=(), carried_answers=(), parent=None, note_counts=()):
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
        # The notes it may keep are read from the message alone, before the write lock is taken, so a long message
        # holds no other write up while it's read (gene #203). What the database says about them is checked inside.
        checked = [personal_note(candidate, text) for candidate in list(notes)[:3]]
        with self.connection() as db:
            db.execute('BEGIN IMMEDIATE')
            if revision != self._privacy_state(db, user_id)[0]:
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
            from .fri_memory_store import before_erasure, count, predates
            count(db, *note_counts)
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
            from .fri_memory_store import SERVER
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
                                                  'AND user_id=? AND at>=?', (guild_id, where, user_id, time.time() - TTL)).fetchone()  # Not an expired one
                # With the messages it came from, so it goes when one is withdrawn (gene #141).
                if save_note(db, guild_id, where, user_id, note, time.time(), channel_id if where == SERVER else None,
                             provenance if attributed else None, learned(note[1])) and first[where]:
                    fresh.add(where)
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
                       'source,response_kind,reaction,allow_closing,burst,provenance,'
                       'reply_message_id,verbatim,speaker_revision,attributed,audience,summary_generation,'
                       'summary_dependencies,drew_on,answer_messages_unknown) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
                       (guild_id, channel_id, user_id, clean(text, 4000), clean(reply, 3500), model, effort,
                        time.time(), source.model_dump_json() if source else '', response_kind,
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
            if response_kind == 'reply':  # And the one Fri noticed since, told once, where it shows.
                fresh.update(row[0] for row in db.execute(
                    'DELETE FROM personal_note_notices WHERE note_id IN (SELECT id FROM personal_notes WHERE guild_id=? AND user_id=? AND channel_id IN (?,?)) '
                    'RETURNING (SELECT channel_id FROM personal_notes WHERE id=note_id)', (guild_id, user_id, SERVER, channel_id)).fetchall())
            shown = SERVER if SERVER in fresh else channel_id if fresh else scope  # The notice names the wider.
            return {'ok': True, 'first_memory': bool(fresh),
                    'memory_scope': 'server' if shown == SERVER else 'conversation'}

    @staticmethod
    def _provenance_current(db, provenance):
        return all(Store._privacy_state(db, s['user_id']) == (s['revision'], True) for s in json.loads(provenance or '[]'))

    @staticmethod
    def _drop_stale_notes(db, guild_id, user_id):
        """For the lists and edits a member acts on: notes past their time, or learned while words of someone whose
        privacy changed since were in view, go first, so none is shown or edited."""
        db.execute('DELETE FROM personal_notes WHERE at<?', (time.time() - TTL,))
        for note_id, provenance in db.execute("SELECT id,provenance FROM personal_notes WHERE guild_id=? AND "
                                              "user_id=? AND provenance<>'[]'", (guild_id, user_id)).fetchall():
            if not Store._provenance_current(db, provenance):
                db.execute('DELETE FROM personal_notes WHERE id=?', (note_id,))

    @staticmethod
    def _personal_context(db, guild_id, channel_id, user_id, origins=False, sources=False):
        """The member's profile and this conversation's own notes: never another conversation's.

        origins: each note also says where a profile note was said (see chat_context), for Fri to recheck.
        sources: and the messages it was learned from, None if unknown (see chat_context).
        """
        from .fri_memory_store import SERVER, learned, limit
        enabled = Store._privacy_state(db, user_id)[1]

        def current(scope):
            # Read only: one learned while other members' words were in view, since changed, is left out (see _drop_stale_notes).
            return [r for r in db.execute(
                'SELECT category,evidence,provenance,origin,sources,sources_at,at FROM personal_notes WHERE guild_id=? AND '
                "channel_id=? AND user_id=? AND at>=? ORDER BY at DESC",
                (guild_id, scope, user_id, time.time() - TTL))
                if Store._provenance_current(db, r['provenance'])][:limit(scope)]
        # Each note says whose words were in view when it was learned: a reply built on it inherits them, as a reply
        # built on an exchange does. A note of unknown provenance (saved before profiles, or by a turn that didn't say)
        # is a conversation note: it shows only where it was said, and so does a reply built on it, as before.
        return {'enabled': enabled,
                'notes': [{'category': r['category'], 'evidence': r['evidence'],
                           'scope': 'server' if scope == SERVER else 'here',
                           'provenance': json.loads(r['provenance'] or '[]'),
                           **({'origin': r['origin'] if scope == SERVER else None} if origins else {}),
                           **({'sources': learned(r)} if sources else {})}
                          for scope in (SERVER, channel_id) for r in current(scope)]}

    def personal_control(self, user_id, action, discord_at=None, margin=0):
        """`discord_at`: when the Discord message or interaction that asked was sent, on Discord's clock, if known: an
        erasure's cutoff for the member's words is that, not Gene's own stamp (HumanMint/fri#337). `margin`: with none,
        how many seconds past Gene's stamp the cutoff is (Red's own deletion, HumanMint/fri#368)."""
        with self.connection() as db:
            db.execute('BEGIN IMMEDIATE')
            db.execute('INSERT INTO personal_preferences VALUES (?,?) ON CONFLICT(user_id) '
                       'DO UPDATE SET enabled=excluded.enabled', (user_id, action == 'enable'))
            if action == 'disable':
                from .fri_explore_store import erase
                erase(db, user_id)
                from .fri_workspace_store import erase as erase_workspace
                erase_workspace(db, user_id)
                from .fri_social_store import erase as erase_social
                erase_social(db, user_id)
                db.execute('DELETE FROM personal_notes WHERE user_id=?', (user_id,))
                from .fri_memory_search import erase as erase_lore
                erase_lore(db, user_id)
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
                self._erase_chats(db, user_id)
            # Invalidate even an in-flight reply that began before memory was toggled.
            self.advance_revision(db, user_id)

    def clear_chats(self, user_id):
        with self.connection() as db:
            db.execute('BEGIN IMMEDIATE')
            self._erase_chats(db, user_id)
            self.advance_revision(db, user_id)

    @staticmethod
    def _erase_chats(db, user_id):
        for table in ('web_research', 'chat_turns', 'chat_pending', 'web_requests', 'web_request_sources'):
            db.execute(f'DELETE FROM {table} WHERE user_id=?', (user_id,))
        db.execute("UPDATE gene_controls SET user_id='deleted',payload='{}',state='cancelled',result='{}' WHERE user_id=?", (user_id,))
        for row in db.execute('SELECT channel_id,authors FROM agent_summaries').fetchall():
            if user_id in json.loads(row['authors']):
                db.execute('DELETE FROM agent_summaries WHERE channel_id=?', (row['channel_id'],))
        # Reports can derive from several people. Remove pending/retained copies
        # conservatively; already delivered Discord messages are separate.
        db.execute('DELETE FROM agent_reports')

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
        from .fri_social_store import withdraw_tasks
        withdraw_tasks(db, guild_id, sources)  # Tasks scheduled from it.
        db.execute(f'DELETE FROM chat_pending WHERE guild_id=? AND conversation_id=? AND user_id=? '
                   f'AND source_id IN ({marks})', (guild_id, conversation_id, user_id, *sources))
        db.execute(f'DELETE FROM web_requests WHERE guild_id=? AND channel_id=? AND user_id=? '
                   f'AND source_id IN ({marks})', (guild_id, conversation_id, user_id, *sources))
        # And research that came from it, by ID: a receipt saved from it, and a permit asked by it or taken from it.
        from .fri_research import withdraw as withdraw_research
        withdraw_research(db, guild_id, sources, user_id)
        Store._withdraw_notes(db, guild_id, user_id, conversation_id, message_id)
        from .fri_memory_search import withdraw_messages
        withdraw_messages(db, guild_id, sources)  # Lore and self-model resting on it.
        from .fri_learning_sources import withdraw as withdraw_learning
        withdraw_learning(db, [message_id])  # A learning report, channel summary or archive observation that read it (gene #244).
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
        rows = {}
        for table, column in (('chat_drawn_messages', 'message_id'), ('chat_answer_ancestors', 'answer_id'),
                              ('chat_answer_messages', 'message_id')):
            for message in sorted(messages):
                for row in db.execute('SELECT t.id,t.user_id,t.reply_message_id,t.answer_key,'
                                      "json_extract(NULLIF(t.source,''),'$.id') AS source_id "
                                      f'FROM {table} d JOIN chat_turns t ON t.id=d.turn_id '
                                      f'WHERE d.guild_id=? AND d.{column}=?', (guild_id, message)):
                    rows.setdefault(row['id'], row)
        return list(rows.values())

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
        from .fri_memory_search import naming as lore_naming
        from .fri_memory_search import withdraw_messages
        from .fri_research import naming as research_naming
        from .fri_research import withdraw as withdraw_research
        from .fri_social_store import tasks_naming, withdraw_tasks
        with self.connection() as db:
            if not (deleted or self._learning(db) is not None or held(db) or noted(db)
                    or tasks_naming(db, guild_id, json.loads(ids)) or naming(db, json.loads(ids)) or summaries_naming(db, guild_id, json.loads(ids))
                    or lore_naming(db, guild_id, json.loads(ids)) or research_naming(db, guild_id, json.loads(ids))):
                return {'ok': True, 'removed': 0}
            db.execute('BEGIN IMMEDIATE')  # Read again once locked: a save may have landed in between.
            # A learning report, channel summary or archive observation that read one, whatever else holds it (gene #244).
            withdraw_learning(db, json.loads(ids))
            summaries_taken(db, guild_id, json.loads(ids))  # And a member summary or a build in flight (gene #249).
            withdraw_messages(db, guild_id, json.loads(ids))  # And lore or self-model resting on one.
            withdraw_tasks(db, guild_id, json.loads(ids))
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
        row = db.execute("SELECT value FROM agent_state WHERE key='learning_claim'").fetchone()
        claim = json.loads(row[0]) if row else None
        return claim.get('at') if isinstance(claim, dict) else None

    def chat_models(self):
        with self.connection() as db:
            return {'selected': self._setting(db, 'chat_model'),
                    'effort': self._setting(db, 'chat_effort'),
                    'models': [row[0] for row in db.execute('SELECT id FROM chat_models ORDER BY id')],
                    'provider': self._providers(db)['provider']}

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
