"""Controller-owned personal reminders and explicitly published game-night plans."""

import datetime as dt
import hashlib
import json
import time
import uuid
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from . import fri_member_summary as fms
from .fri_channel_withdrawal import channel_of, withdrawn
from .fri_member_summary import HELD_WRITE, current_writes, held_writes
from .fri_workspace_store import Workspace
from .privacy import redact
from .store import LOOP_SETTLED_SECONDS, Held

ACTIVE = ('pending', 'scheduled', 'claimed', 'sending')
REMINDERS = 'fri_reminder_dependencies'
# One-shot scheduled tasks (remind, agent_task, checkin) have their own tables, so Gene main and Fri v1.0.9 keep working on a rollback.
TASK_KINDS, TASKS_DEP, LIVE = ('remind', 'agent_task', 'checkin'), 'fri_task_dependencies', f'state IN {ACTIVE}'
CHECKIN_MIN_LEAD, CHECKIN_MAX_LEAD, MEMBER_CHECKIN_COOLDOWN, CHANNEL_CHECKIN_COOLDOWN = 1800, 14*86400, 48*3600, 24*3600
MAX_MEMBER_TASKS, MAX_MEMBER_AGENT_TASKS, MAX_SERVER_TASKS, MAX_SERVER_AGENT_TASKS, MAX_CHANNEL_CHECKINS = 10, 3, 200, 50, 2
SUPPRESS = "state='suppressed',body='',result_note=''"
CANCEL = "state=CASE WHEN state IN ('scheduled','claimed') THEN 'cancelled' ELSE state END,body='',result_note=''"


def local_timestamp(value, timezone, *, now=None):
    """Reject nonexistent/ambiguous wall times rather than guessing a DST fold."""
    now = time.time() if now is None else now
    try:
        zone = ZoneInfo(timezone)
        wall = dt.datetime.fromisoformat(value)
    except (ValueError, ZoneInfoNotFoundError):
        raise ValueError('Use a local date/time and an IANA timezone, such as America/Los_Angeles or UTC.') from None
    if wall.tzinfo is not None or wall.second or wall.microsecond:
        raise ValueError('Use a local date/time to the minute, with the timezone supplied separately.')
    candidates = {wall.replace(tzinfo=zone, fold=fold).timestamp() for fold in (0, 1)
                  if dt.datetime.fromtimestamp(wall.replace(tzinfo=zone, fold=fold).timestamp(), zone).replace(tzinfo=None) == wall}
    if len(candidates) != 1:
        raise ValueError('That local time is ambiguous or does not exist because of daylight saving time. Choose an unambiguous time, or supply the exact time in UTC.')
    timestamp = candidates.pop()
    if not now+60 <= timestamp <= now+30*86400:
        raise ValueError('Choose a time at least one minute and at most 30 days from now.')
    return timestamp


def initialize(db):
    db.executescript('''
        CREATE TABLE IF NOT EXISTS fri_reminders (
            id TEXT PRIMARY KEY, guild_id TEXT NOT NULL, user_id TEXT NOT NULL,
            dm_id TEXT NOT NULL, body TEXT NOT NULL, local_time TEXT NOT NULL,
            timezone TEXT NOT NULL, due REAL NOT NULL, state TEXT NOT NULL,
            revision INTEGER NOT NULL, source_id TEXT NOT NULL UNIQUE,
            payload TEXT NOT NULL, preview_id TEXT NOT NULL DEFAULT '',
            created REAL NOT NULL, expires REAL NOT NULL, lease TEXT NOT NULL DEFAULT '',
            lease_until REAL NOT NULL DEFAULT 0, message_id TEXT NOT NULL DEFAULT ''
        );
        CREATE TABLE IF NOT EXISTS fri_plans (
            id TEXT PRIMARY KEY, guild_id TEXT NOT NULL, user_id TEXT NOT NULL,
            channel_id TEXT NOT NULL, title TEXT NOT NULL, slots TEXT NOT NULL,
            timezone TEXT NOT NULL, state TEXT NOT NULL, selected INTEGER NOT NULL DEFAULT -1,
            revision INTEGER NOT NULL, source_id TEXT NOT NULL UNIQUE, payload TEXT NOT NULL,
            preview_id TEXT NOT NULL DEFAULT '', created REAL NOT NULL, expires REAL NOT NULL
        );
        CREATE TABLE IF NOT EXISTS fri_plan_votes (
            plan_id TEXT NOT NULL REFERENCES fri_plans(id) ON DELETE CASCADE,
            user_id TEXT NOT NULL, available TEXT NOT NULL DEFAULT '[]', rsvp TEXT NOT NULL DEFAULT '',
            PRIMARY KEY(plan_id,user_id)
        );
        CREATE TABLE IF NOT EXISTS fri_social_events (
            event_id TEXT PRIMARY KEY, item_id TEXT NOT NULL, user_id TEXT NOT NULL,
            payload TEXT NOT NULL, created REAL NOT NULL
        );
        -- As for saved work: other members' summaries a reminder's text may repeat (fri #216), with each member's
        -- privacy revision then.
        CREATE TABLE IF NOT EXISTS fri_reminder_dependencies (
            reminder_id TEXT NOT NULL REFERENCES fri_reminders(id) ON DELETE CASCADE, guild_id TEXT NOT NULL,
            user_id TEXT NOT NULL, generation INTEGER NOT NULL, revision INTEGER, PRIMARY KEY(reminder_id, user_id)
        );
        CREATE TABLE IF NOT EXISTS fri_tasks (
            id TEXT PRIMARY KEY, guild_id TEXT NOT NULL, user_id TEXT NOT NULL, channel_id TEXT NOT NULL, conversation_id TEXT NOT NULL,
            kind TEXT NOT NULL, body TEXT NOT NULL, local_time TEXT NOT NULL, timezone TEXT NOT NULL, due REAL NOT NULL, state TEXT NOT NULL,
            revision INTEGER NOT NULL, own_summary_gen INTEGER, source_id TEXT NOT NULL, source_digest TEXT NOT NULL DEFAULT '',
            payload TEXT NOT NULL, created REAL NOT NULL, expires REAL NOT NULL, lease TEXT NOT NULL DEFAULT '', lease_until REAL NOT NULL DEFAULT 0,
            message_id TEXT NOT NULL DEFAULT '', result_note TEXT NOT NULL DEFAULT '', UNIQUE(source_id, kind)
        );
        CREATE INDEX IF NOT EXISTS fri_tasks_due ON fri_tasks(state, due); CREATE INDEX IF NOT EXISTS fri_tasks_owner ON fri_tasks(guild_id, user_id, state);
        CREATE INDEX IF NOT EXISTS fri_tasks_source ON fri_tasks(guild_id, source_id); CREATE INDEX IF NOT EXISTS fri_tasks_checkin_cd ON fri_tasks(guild_id, kind, channel_id, due);
        CREATE TABLE IF NOT EXISTS fri_task_dependencies (
            task_id TEXT NOT NULL REFERENCES fri_tasks(id) ON DELETE CASCADE, guild_id TEXT NOT NULL,
            user_id TEXT NOT NULL, generation INTEGER NOT NULL, revision INTEGER, PRIMARY KEY(task_id, user_id)
        );
    ''')


def task_triggers(db):
    """Whatever an older controller in a rollback window writes that ends a task (memory off, a revision move, a message or channel withdrawn, a summary gone or replaced) cancels it and wipes its words."""
    cancel = f'UPDATE fri_tasks SET {CANCEL} WHERE '

    def depends(where):
        return f'EXISTS (SELECT 1 FROM {TASKS_DEP} d WHERE d.task_id=fri_tasks.id AND {where})'
    revised = (f'{cancel}(user_id=NEW.user_id AND revision IS NOT NEW.revision) OR '
               + depends('d.user_id=NEW.user_id AND d.revision IS NOT NEW.revision')
               + f'; DELETE FROM {TASKS_DEP} WHERE user_id=NEW.user_id AND revision IS NOT NEW.revision;')
    said = f'{cancel}guild_id=NEW.guild_id AND source_id=NEW.message_id;'
    now = 'coalesce((SELECT generation FROM fri_member_summary_generations g WHERE g.guild_id=OLD.guild_id AND g.user_id=OLD.user_id),0)'

    def summary(goes):  # goes: when a task at this generation goes (a rebuild sent the old summary carries the rest on)
        mine = 'guild_id=OLD.guild_id AND user_id=OLD.user_id AND '
        return (f"{cancel}guild_id=OLD.guild_id AND ((user_id=OLD.user_id AND own_summary_gen IS NOT NULL AND {goes.format('own_summary_gen')}) OR "
                + depends('d.' + mine + goes.format('d.generation')) + f"); DELETE FROM {TASKS_DEP} WHERE {mine}{goes.format('generation')};")
    off = 'DELETE FROM fri_tasks WHERE user_id=NEW.user_id;'
    triggers = (('fri_tasks_memory_off_ins', 'AFTER INSERT ON personal_preferences WHEN NEW.enabled=0', off),
                ('fri_tasks_memory_off_upd', 'AFTER UPDATE OF enabled ON personal_preferences WHEN NEW.enabled=0', off),
                ('fri_tasks_rev_ins', 'AFTER INSERT ON chat_revisions', revised),
                ('fri_tasks_rev_upd', 'AFTER UPDATE OF revision ON chat_revisions', revised),
                ('fri_tasks_turn_withdrawn', 'AFTER INSERT ON chat_turn_withdrawals', said),
                ('fri_tasks_fence_withdrawn', 'AFTER INSERT ON chat_message_fences', said),
                ('fri_tasks_channel_withdrawn', 'AFTER INSERT ON chat_channel_withdrawals', f"{cancel}guild_id=NEW.guild_id AND conversation_id='public:'||NEW.channel_id;"),
                ('fri_tasks_summary_gone', 'AFTER DELETE ON fri_member_summaries', summary('1')),
                ('fri_tasks_summary_replaced', 'AFTER UPDATE ON fri_member_summaries', summary(f'(NOT ({fms.COVERED}) OR {{}} IS NOT {now})')),
                ('fri_tasks_own_writes_gone', 'AFTER DELETE ON fri_tasks', f"DELETE FROM fri_own_summary_writes WHERE kind='{TASKS_DEP}' AND item=OLD.id;"))
    began = not db.in_transaction  # In one transaction, as summary_triggers does, so no start finds one missing.
    if began:
        db.execute('BEGIN IMMEDIATE')
    for name, event, body in triggers:
        db.execute(f'DROP TRIGGER IF EXISTS {name}')
        db.execute(f'CREATE TRIGGER {name} {event} BEGIN {body} END')
    if began:
        db.commit()
    settle_tasks(db)  # And what an older controller left meanwhile (or before these triggers existed) ends the task too.


def settle_tasks(db):
    for row in db.execute("SELECT * FROM fri_tasks WHERE body<>''").fetchall():
        if Social._void(db, row):
            db.execute(f'UPDATE fri_tasks SET {CANCEL} WHERE id=?', (row['id'],))


def tasks_naming(db, guild_id, message_ids):
    return bool(db.execute('SELECT 1 FROM fri_tasks WHERE guild_id=? AND source_id IN (SELECT value FROM json_each(?))', (guild_id, json.dumps(sorted(map(str, message_ids))))).fetchone())


def withdraw_tasks(db, guild_id, ids, column='source_id'):
    """Tasks scheduled from these messages (or, by column, in these conversations) are cancelled, their words wiped."""
    db.execute(f'UPDATE fri_tasks SET {CANCEL} WHERE guild_id=? AND {column} IN (SELECT value FROM json_each(?))', (guild_id, json.dumps(sorted(map(str, ids)))))


def erase(db, user):
    db.execute('DELETE FROM fri_social_events WHERE user_id=? OR item_id IN '
               '(SELECT id FROM fri_reminders WHERE user_id=? UNION SELECT id FROM fri_plans WHERE user_id=?)', (user, user, user))
    db.execute('DELETE FROM fri_reminders WHERE user_id=?', (user,))
    db.execute('DELETE FROM fri_plans WHERE user_id=?', (user,))
    db.execute('DELETE FROM fri_plan_votes WHERE user_id=?', (user,))
    db.execute('DELETE FROM fri_tasks WHERE user_id=?', (user,))


def fresh(source, scope, *, interaction=False):
    source.check(scope['guild_id'], scope['conversation_id'], scope['user_id'])
    if source.kind != ('discord_interaction' if interaction else 'discord_message') or not -5 <= time.time()-source.timestamp().timestamp() <= (120 if interaction else 300):
        raise ValueError('A matching fresh Discord event is required.')


def digest(*items):
    return hashlib.sha256(json.dumps(items, sort_keys=True).encode()).hexdigest()


class Social:
    def __init__(self, store):
        self.store = store

    @staticmethod
    def prune(db):
        now = time.time()
        db.execute("UPDATE fri_reminders SET state='expired' WHERE state='pending' AND created<?", (now-900,))
        for table in ('fri_reminders', 'fri_tasks'):
            # A crash before the sending fence cannot post; after it, never replay. Never deleted mid-send: it settles first and keeps its day.
            db.execute(f"UPDATE {table} SET state=CASE WHEN state='sending' THEN 'uncertain' ELSE 'failed' END,expires=max(expires,lease_until+?) WHERE state IN ('claimed','sending') AND lease_until<?", (LOOP_SETTLED_SECONDS, now))
            db.execute(f"DELETE FROM {table} WHERE expires<? AND NOT (state IN ('claimed','sending') AND lease_until>=?)", (now, now))
        db.execute('DELETE FROM fri_plans WHERE expires<?', (now,))
        db.execute("UPDATE fri_plans SET state='expired' WHERE state='pending' AND created<?", (now-900,))
        db.execute('DELETE FROM fri_social_events WHERE created<?', (now-31*86400,))

    @staticmethod
    def preserve_confirmed(db, user, revision):
        """Carry existing confirmation across one item edit, in its transaction.

        Expire delivery leases first. Never promote pending or stale work, renew
        a lease, clear a sending fence, or recreate a deleted reminder.
        """
        Social.prune(db)
        # Chat revisions are global per member, including memory in Discord Lab.
        db.execute("UPDATE fri_reminders SET revision=? WHERE user_id=? "
                   "AND revision=? AND state IN ('scheduled','claimed','sending')",
                   (revision+1, user, revision))
        # A check-in is never carried: it was the member's to refuse once, and a changed setting is a refusal.
        db.execute("UPDATE fri_tasks SET revision=? WHERE user_id=? AND revision=? AND kind!='checkin' AND state IN ('scheduled','claimed','sending')",
                   (revision+1, user, revision))

    @staticmethod
    def reminder_row(db, item, scope=None):
        row = db.execute('SELECT * FROM fri_reminders WHERE id=?', (item,)).fetchone()
        if not row or (scope and (row['guild_id'] != scope['guild_id'] or row['user_id'] != scope['user_id'] or scope['conversation_id'] != 'private:'+row['dm_id'])):
            raise KeyError('Reminder unavailable in this DM')
        return dict(row)

    def reminder_prepare(self, scope, source, revision, body, local_time, timezone, *, summary_generation=None,
                         summary_dependencies=()):
        """summary_generation: as for saved work, refused once it moved (fri #171), and kept out of the digest. So are
        summary_dependencies, which are also kept with it (fri #216)."""
        from .store import Store
        fresh(source, scope)
        if source.guild_id is not None or not scope['conversation_id'].startswith('private:'):
            raise ValueError('Prepare personal reminders in your verified member DM.')
        if not body.strip() or len(body) > 1000 or redact(body) != body:
            raise ValueError('Keep reminder text within 1000 characters without credentials.')
        due = local_timestamp(local_time, timezone)
        payload = digest(scope, revision, body, local_time, timezone)
        with self.store.connection() as db:
            db.execute('BEGIN IMMEDIATE')
            self.prune(db)
            # The one a retry answers with holds nothing of a summary since lapsed (gene #158).
            current_writes(db, REMINDERS, 'SELECT id FROM fri_reminders WHERE source_id=?', (source.id,))
            Workspace.revision(db, scope['user_id'], revision)
            Store._summary_unchanged(db, scope['guild_id'], scope['user_id'], summary_generation)
            Store._dependencies_unchanged(db, scope['guild_id'], summary_dependencies)
            old = db.execute('SELECT * FROM fri_reminders WHERE source_id=?', (source.id,)).fetchone()
            if old:
                if old['payload'] != payload:
                    raise ValueError('This message already prepared another reminder. Send a new message to change it.')
                return dict(old)
            if db.execute("SELECT COUNT(*) FROM fri_reminders WHERE user_id=? AND state IN ('pending','scheduled','claimed','sending')", (scope['user_id'],)).fetchone()[0] >= 5:
                raise ValueError('You can have up to five pending or scheduled reminders. Cancel one first.')
            if db.execute("SELECT COUNT(*) FROM fri_reminders WHERE state IN ('pending','scheduled','claimed','sending')").fetchone()[0] >= 200:
                raise ValueError('The server reminder allowance is full.')
            item, now = uuid.uuid4().hex, time.time()
            db.execute('INSERT INTO fri_reminders(id,guild_id,user_id,dm_id,body,local_time,timezone,due,state,revision,source_id,payload,created,expires) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
                       (item, scope['guild_id'], scope['user_id'], source.channel_id, body, local_time, timezone, due, 'pending', revision, source.id, payload, now, due+7*86400))
            fms.depend_write(db, 'fri_reminder_dependencies', item, scope, summary_dependencies,
                         own=summary_generation is not None)
            return self.reminder_row(db, item)

    def reminder_list(self, scope):
        dm = scope['conversation_id'].split(':')[1]
        with self.store.connection() as db:
            self.prune(db)
            # Whatever is shown holds nothing of a summary since lapsed (gene #158), nor of one held back until it's read
            # again, which is left out for now (HumanMint/fri#355).
            shown = ('SELECT id FROM fri_reminders WHERE guild_id=? AND user_id=? AND dm_id=?',
                     (scope['guild_id'], scope['user_id'], dm))
            current_writes(db, REMINDERS, *shown, held_back=False)
            held = held_writes(db, REMINDERS, *shown)
            return {'items': [dict(r) for r in db.execute('SELECT id,body,due,local_time,timezone,state,message_id FROM fri_reminders WHERE guild_id=? AND user_id=? AND dm_id=? ORDER BY due DESC LIMIT 15',
                            (scope['guild_id'], scope['user_id'], dm)) if r['id'] not in held]}

    def reminder_read(self, item, scope):
        with self.store.connection() as db:
            self.prune(db)
            current_writes(db, REMINDERS, 'SELECT ?', (item,))
            return self.reminder_row(db, item, scope)

    def bind(self, kind, item, scope, message_id):
        with self.store.connection() as db:
            db.execute('BEGIN IMMEDIATE')
            row = self.reminder_row(db, item, scope) if kind == 'reminder' else self.plan_row(db, item, scope)
            if row['user_id'] != scope['user_id']:
                raise ValueError('Only the organizer can bind a preview.')
            if row['state'] != 'pending' or (row['preview_id'] and row['preview_id'] != message_id):
                raise ValueError('This preview is already bound or inactive.')
            table = 'fri_reminders' if kind == 'reminder' else 'fri_plans'
            db.execute(f'UPDATE {table} SET preview_id=? WHERE id=?', (message_id, item))

    def reminder_decide(self, item, scope, source, revision, decision, preview_id=''):
        fresh(source, scope, interaction=bool(preview_id))
        if source.guild_id is not None or decision not in ('confirm', 'cancel'):
            raise ValueError('Use your own reminder DM preview.')
        with self.store.connection() as db:
            db.execute('BEGIN IMMEDIATE')
            self.prune(db)
            # Confirming shows it back, and schedules it. A cancel goes through while a summary it depends on is held
            # back; a confirm waits (HumanMint/fri#355).
            current_writes(db, REMINDERS, 'SELECT ?', (item,), held_back=decision != 'cancel')
            row = self.reminder_row(db, item, scope)
            if preview_id and (not row['preview_id'] or preview_id != row['preview_id']):
                raise ValueError('Use the original bound reminder preview.')
            if decision == 'confirm':
                Workspace.revision(db, scope['user_id'], revision)
                if not preview_id or row['revision'] != revision or row['due'] < time.time()+30:
                    raise ValueError('Prepare a fresh reminder preview; its time or privacy settings changed.')
                if row['state'] == 'pending':
                    db.execute("UPDATE fri_reminders SET state='scheduled' WHERE id=?", (item,))
            elif row['state'] in ('pending', 'scheduled', 'claimed'):
                db.execute("UPDATE fri_reminders SET state='cancelled',body='' WHERE id=?", (item,))
            return self.reminder_row(db, item, scope)

    def reminder_claim(self):
        with self.store.connection() as db:
            db.execute('BEGIN IMMEDIATE')
            self.prune(db)
            # Delivery is authorized only for one holding nothing of a summary since lapsed (gene #158).
            now = time.time()
            due = ("SELECT id FROM fri_reminders WHERE state='scheduled' AND due<=?", (now,))
            current_writes(db, REMINDERS, *due, held_back=False)
            held = held_writes(db, REMINDERS, *due)  # Waits while a summary it depends on is (HumanMint/fri#355).
            for row in db.execute("SELECT * FROM fri_reminders WHERE state='scheduled' AND due<=? ORDER BY due", (now,)).fetchall():
                if row['id'] in held:
                    continue
                try:
                    Workspace.revision(db, row['user_id'], row['revision'])
                except ValueError:
                    db.execute("UPDATE fri_reminders SET state='cancelled',body='' WHERE id=?", (row['id'],))
                    continue
                lease = uuid.uuid4().hex
                db.execute("UPDATE fri_reminders SET state='claimed',lease=?,lease_until=? WHERE id=?", (lease, time.time()+120, row['id']))
                return {**dict(row), 'state': 'claimed', 'lease': lease}
            return None

    def reminder_sending(self, item, lease):
        with self.store.connection() as db:
            db.execute('BEGIN IMMEDIATE')
            self.prune(db)
            current_writes(db, REMINDERS, 'SELECT ?', (item,), held_back=False)
            row = self.reminder_row(db, item)
            if row['state'] != 'claimed' or row['lease'] != lease:
                raise ValueError('Reminder delivery is no longer authorized.')
            if held_writes(db, REMINDERS, 'SELECT ?', (item,)):
                # A summary it depends on was held back after the claim. Nothing was sent: it's scheduled again, with
                # no lease, and goes once that checks out; the answer says it's held, not refused (HumanMint/fri#355).
                db.execute("UPDATE fri_reminders SET state='scheduled',lease='',lease_until=0 WHERE id=?", (item,))
                db.commit()
                raise Held(HELD_WRITE)
            Workspace.revision(db, row['user_id'], row['revision'])
            db.execute("UPDATE fri_reminders SET state='sending',lease_until=? WHERE id=?", (time.time()+120, item))
            return {**row, 'state': 'sending'}

    def reminder_finish(self, item, lease, state, message_id=''):
        with self.store.connection() as db:
            db.execute('BEGIN IMMEDIATE')
            row = self.reminder_row(db, item)
            if row['lease'] != lease or row['state'] not in ('claimed', 'sending', 'uncertain', state):
                raise ValueError('This reminder delivery is closed.')
            if state not in ('sent', 'failed', 'uncertain') or (state == 'sent' and (not message_id or (row['message_id'] and row['message_id'] != message_id))):
                raise ValueError('A successful delivery needs its exact Discord message ID.')
            # A late send (Fri down most of a week) would otherwise expire before its day in open loops is up.
            db.execute('UPDATE fri_reminders SET state=?,message_id=?,expires=max(expires,lease_until+?) WHERE id=?',
                       (state, message_id, LOOP_SETTLED_SECONDS, item))
            return {'state': state}

    @staticmethod
    def _task(db, item):
        row = db.execute('SELECT * FROM fri_tasks WHERE id=?', (item,)).fetchone()
        if not row:
            raise KeyError('Task unavailable')
        return dict(row)

    @staticmethod
    def _void(db, row):
        """Whether a task may no longer go: memory or the privacy revision moved, the own summary it drew on went, or its message or channel was withdrawn."""
        from .store import Store
        guild, user, source, gen = row['guild_id'], row['user_id'], row['source_id'], row['own_summary_gen']
        here = channel_of(row['conversation_id'])  # Its thread's channel too, as known when it was scheduled.
        above = db.execute('SELECT parent_id FROM chat_thread_parents WHERE guild_id=? AND thread_id=?', (guild, here)).fetchone()
        return (Store._privacy_state(db, user) != (row['revision'], True) or withdrawn(db, guild, [here, above and above[0]])
                or (gen is not None and (fms.generation(db, guild, user) != gen or fms.kept(db, guild, user) is None))  # kept: not lapsed
                or bool(db.execute('SELECT 1 FROM chat_turn_withdrawals WHERE guild_id=?1 AND message_id=?2 UNION ALL SELECT 1 '
                                   'FROM chat_message_fences WHERE guild_id=?1 AND message_id=?2', (guild, source)).fetchone()))

    @staticmethod
    def _cooling(db, row, now):
        """A check-in just went to this member (48 hours) or, in a channel, to anyone there (24 hours)."""
        sql = "SELECT 1 FROM fri_tasks WHERE guild_id=? AND {}=? AND kind='checkin' AND state IN ('sent','uncertain') AND max(due,lease_until)>?"
        return (bool(db.execute(sql.format('user_id'), (row['guild_id'], row['user_id'], now-MEMBER_CHECKIN_COOLDOWN)).fetchone())
                or row['conversation_id'].startswith('public:') and bool(db.execute(sql.format('channel_id'), (row['guild_id'], row['channel_id'], now-CHANNEL_CHECKIN_COOLDOWN)).fetchone()))

    @classmethod
    def _stop(cls, db, row, now):  # What ends a task about to go out, if anything.
        return CANCEL if cls._void(db, row) else SUPPRESS if row['kind'] == 'checkin' and cls._cooling(db, row, now) else None

    def task_schedule(self, scope, source, revision, kind, body, local_time, timezone, *, source_digest='',
                      summary_generation=None, summary_dependencies=(), request_text=''):
        """A one-shot task back to this conversation (the model never picks where); summary arguments as for reminder_prepare."""
        from .store import Store
        fresh(source, scope)
        public = source.guild_id is not None
        if kind not in TASK_KINDS or not scope['conversation_id'].startswith('public:' if public else 'private:'):
            raise ValueError('Schedule from your own DM or an allowed server channel, as a reminder, task or check-in.')
        if (not body.strip() or len(body) > (200 if kind == 'checkin' else 600) or redact(body) != body
                or any(ping in body.casefold() for ping in ('@everyone', '@here', '<@&'))):
            raise ValueError('Keep it short, without credentials or role pings.')
        if public and ' '.join(body.casefold().split()) not in ' '.join(request_text.casefold().split()):  # As plan_prepare: only their own current message goes to the channel.
            raise ValueError('In a public channel, task text must come from your own current message rather than other members’ context.')
        due, now = local_timestamp(local_time, timezone), time.time()
        if kind == 'checkin' and not now+CHECKIN_MIN_LEAD <= due <= now+CHECKIN_MAX_LEAD:
            raise ValueError('A check-in goes out between 30 minutes and 14 days from now.')
        payload = digest(scope, revision, kind, body, local_time, timezone, source_digest)
        row = {**scope, 'channel_id': source.channel_id, 'revision': revision, 'source_id': source.id, 'own_summary_gen': summary_generation}
        guild, user = scope['guild_id'], scope['user_id']
        with self.store.connection() as db:
            db.execute('BEGIN IMMEDIATE')
            self.prune(db)
            if public and scope['channel_id'] != source.channel_id:  # A thread: its channel's withdrawal takes it too.
                db.execute('INSERT INTO chat_thread_parents VALUES (?,?,?,?) ON CONFLICT(guild_id,thread_id) DO UPDATE SET '
                           'parent_id=excluded.parent_id,at=excluded.at', (guild, source.channel_id, scope['channel_id'], now))
            fms.current_writes(db, TASKS_DEP, 'SELECT id FROM fri_tasks WHERE source_id=? AND kind=?', (source.id, kind))
            Store._summary_unchanged(db, guild, user, summary_generation)
            Store._dependencies_unchanged(db, guild, summary_dependencies)
            if self._void(db, row):
                raise ValueError('Memory changed or is off, or that message was withdrawn. Ask again.')
            old = db.execute('SELECT * FROM fri_tasks WHERE source_id=? AND kind=?', (source.id, kind)).fetchone()
            if old:
                if old['payload'] != payload:
                    raise ValueError('This message already scheduled another task. Send a new message to change it.')
                return dict(old)
            member, server, agent, server_agent, checkin, channel = db.execute(
                f"SELECT COUNT(*) FILTER (WHERE kind!='checkin' AND user_id=?), COUNT(*) FILTER (WHERE kind!='checkin'), "
                f"COUNT(*) FILTER (WHERE kind='agent_task' AND user_id=?), COUNT(*) FILTER (WHERE kind='agent_task'), "
                f"COUNT(*) FILTER (WHERE kind='checkin' AND user_id=?), COUNT(*) FILTER (WHERE kind='checkin' AND channel_id=?) "
                f"FROM fri_tasks WHERE guild_id=? AND {LIVE}", (user, user, user, source.channel_id, guild)).fetchone()
            over = ((checkin or self._cooling(db, row, now) or public and channel >= MAX_CHANNEL_CHECKINS) if kind == 'checkin'
                    else member >= MAX_MEMBER_TASKS or server >= MAX_SERVER_TASKS or kind == 'agent_task' and (
                        agent >= MAX_MEMBER_AGENT_TASKS or server_agent >= MAX_SERVER_AGENT_TASKS))
            if over:
                raise ValueError('Task limit reached, or too soon after a check-in (one per member every 48 hours, one per channel a day).')
            item = uuid.uuid4().hex
            db.execute('INSERT INTO fri_tasks(id,guild_id,user_id,channel_id,conversation_id,kind,body,local_time,timezone,due,state,revision,'
                       'own_summary_gen,source_id,source_digest,payload,created,expires) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
                       (item, guild, user, source.channel_id, scope['conversation_id'], kind, body, local_time, timezone, due, 'scheduled',
                        revision, summary_generation, source.id, source_digest, payload, now, due+7*86400))
            fms.depend_write(db, TASKS_DEP, item, scope, summary_dependencies, own=summary_generation is not None)
            return self._task(db, item)

    def task_list(self, scope, *, include_recent=False):
        """What the member scheduled: from a server channel only what was scheduled there, from their DM everything (legacy reminders too)."""
        now, public = time.time(), scope['conversation_id'].startswith('public:')
        key = (scope['guild_id'], scope['user_id'])
        recent = (int(include_recent), now-LOOP_SETTLED_SECONDS)
        with self.store.connection() as db:
            self.prune(db)
            settle_tasks(db)  # What a lapsed summary or a withdrawal ended is wiped before it's listed.

            def read(table, deps, columns, where, args):
                ids = (f'SELECT id FROM {table} WHERE {where}', args)
                current_writes(db, deps, *ids, held_back=False)
                held = held_writes(db, deps, *ids)
                key = 'task_id' if deps == TASKS_DEP else 'reminder_id'  # Whose words each may repeat, for the panel's rechecks.
                def derived(row):  # Drawn on a member summary (theirs or others'): hidden while summaries can't be shown.
                    users = sorted(r[0] for r in db.execute(f'SELECT user_id FROM {deps} WHERE {key}=?', (row['id'],)))
                    return {**row, 'dep_users': users, 'summary_derived': bool(row.get('summary_derived') or users or db.execute(
                        'SELECT 1 FROM fri_own_summary_writes WHERE kind=? AND item=?', (deps, row['id'])).fetchone())}
                return [derived(row)
                        for row in map(dict, db.execute(f'SELECT {columns} FROM {table} WHERE {where} AND ({LIVE} OR (?=1 AND max(due,lease_until)>?))',
                                                        (*args, *recent))) if row['id'] not in held]
            rows = read('fri_tasks', TASKS_DEP, 'id,kind,body,due,local_time,timezone,state,message_id,result_note,source_id,conversation_id,own_summary_gen IS NOT NULL AS summary_derived',
                        'guild_id=? AND user_id=?' + ' AND conversation_id=?' * public, (*key, *[scope['conversation_id']] * public))
            if not public:
                rows += [{**row, 'legacy': True, 'kind': 'remind'} for row in read('fri_reminders', REMINDERS, 'id,body,due,local_time,timezone,state,message_id,source_id',
                                                                                'guild_id=? AND user_id=? AND dm_id=?', (*key, scope['conversation_id'][8:]))]
            return {'items': sorted(rows, key=lambda row: (row['state'] not in ACTIVE, row['due'] * (1 if row['state'] in ACTIVE else -1)))[:25]}

    def task_cancel(self, item, scope, source, revision, *, interaction=False):
        """Cancel one of their tasks: a server channel's from there, any from their DM (and a legacy reminder). One going out now isn't."""
        fresh(source, scope, interaction=interaction)
        public = scope['conversation_id'].startswith('public:')
        with self.store.connection() as db:
            db.execute('BEGIN IMMEDIATE')
            self.prune(db)
            Workspace.revision(db, scope['user_id'], revision)
            row = db.execute('SELECT * FROM fri_tasks WHERE id=?', (item,)).fetchone()
            if row and (row['guild_id'], row['user_id']) == (scope['guild_id'], scope['user_id']) and (
                    not public or row['conversation_id'] == scope['conversation_id']):
                if row['state'] in ('scheduled', 'claimed'):
                    db.execute(f'UPDATE fri_tasks SET {CANCEL} WHERE id=?', (item,))
                return self._task(db, item)
            if public:
                raise KeyError('Task unavailable in this channel')
            if self.reminder_row(db, item, scope)['state'] in ('pending', 'scheduled', 'claimed'):  # From before tasks.
                db.execute("UPDATE fri_reminders SET state='cancelled',body='' WHERE id=?", (item,))
            return {'id': item, 'kind': 'remind', 'legacy': True, 'state': self.reminder_row(db, item, scope)['state']}

    def task_claim(self):
        with self.store.connection() as db:
            db.execute('BEGIN IMMEDIATE')
            self.prune(db)
            now = time.time()
            due = ("SELECT id FROM fri_tasks WHERE state='scheduled' AND due<=?", (now,))
            current_writes(db, TASKS_DEP, *due, held_back=False)
            held = held_writes(db, TASKS_DEP, *due)
            for row in db.execute("SELECT * FROM fri_tasks WHERE state='scheduled' AND due<=? ORDER BY due", (now,)).fetchall():
                if row['id'] in held:
                    continue
                if stop := self._stop(db, row, now):
                    db.execute(f'UPDATE fri_tasks SET {stop} WHERE id=?', (row['id'],))
                else:
                    lease, until = uuid.uuid4().hex, now+(180 if row['kind'] == 'agent_task' else 120)
                    db.execute("UPDATE fri_tasks SET state='claimed',lease=?,lease_until=? WHERE id=?", (lease, until, row['id']))
                    return {**dict(row), 'state': 'claimed', 'lease': lease, 'lease_until': until}
            return None

    def task_ready(self, item, lease):
        """Whether it may still go (the controller's own checks, as before sending), before anything is asked of a provider."""
        return self.task_sending(item, lease, sending=False)

    def task_sending(self, item, lease, sending=True):
        with self.store.connection() as db:
            db.execute('BEGIN IMMEDIATE')
            self.prune(db)
            current_writes(db, TASKS_DEP, 'SELECT ?', (item,), held_back=False)
            row, now = self._task(db, item), time.time()
            if row['state'] != 'claimed' or row['lease'] != lease:
                raise ValueError('Task delivery is no longer authorized.')
            if held_writes(db, TASKS_DEP, 'SELECT ?', (item,)):
                db.execute("UPDATE fri_tasks SET state='scheduled',lease='',lease_until=0 WHERE id=?", (item,))
                db.commit()
                raise Held(HELD_WRITE)
            if stop := self._stop(db, row, now):
                db.execute(f'UPDATE fri_tasks SET {stop} WHERE id=?', (item,))
                db.commit()  # Settled for good, though the refusal undoes the rest.
                raise ValueError('Task delivery is no longer authorized.')
            if not sending:
                return {'ok': True}
            db.execute("UPDATE fri_tasks SET state='sending',lease_until=? WHERE id=?", (now+120, item))
            return {**row, 'state': 'sending'}

    def task_finish(self, item, lease, state, message_id='', result_note=''):
        if state not in ('sent', 'failed', 'uncertain', 'cancelled', 'suppressed') or (state == 'sent' and not message_id):
            raise ValueError('A successful delivery needs its exact Discord message ID.')
        with self.store.connection() as db:
            db.execute('BEGIN IMMEDIATE')
            row = self._task(db, item)
            if row['lease'] != lease or row['state'] not in ('claimed', 'sending', 'uncertain', state):
                raise ValueError('This task delivery is closed.')
            if state == 'sent' and row['message_id'] and row['message_id'] != message_id:
                raise ValueError('A successful delivery needs its exact Discord message ID.')
            wipe = state in ('cancelled', 'suppressed')
            db.execute('UPDATE fri_tasks SET state=?,message_id=?,body=?,result_note=?,expires=max(expires,lease_until+?) WHERE id=?',
                       (state, message_id, '' if wipe else row['body'], '' if wipe else redact(result_note)[:200], LOOP_SETTLED_SECONDS, item))
            return {'state': state}

    @staticmethod
    def plan_row(db, item, scope=None):
        row = db.execute('SELECT * FROM fri_plans WHERE id=?', (item,)).fetchone()
        if not row or (scope and (row['guild_id'] != scope['guild_id'] or scope['conversation_id'] != 'public:'+row['channel_id'])):
            raise KeyError('Plan unavailable in this channel')
        result = dict(row)
        result['slots'] = json.loads(result['slots'])
        votes = db.execute('SELECT available,rsvp FROM fri_plan_votes WHERE plan_id=?', (item,)).fetchall()
        result['available'] = [sum(i in json.loads(v['available']) for v in votes) for i in range(len(result['slots']))]
        result['rsvps'] = {choice: sum(v['rsvp'] == choice for v in votes) for choice in ('going', 'maybe', 'cannot')}
        return result

    def plan_prepare(self, scope, source, revision, title, local_times, timezone, request_text):
        fresh(source, scope)
        if source.guild_id is None or not scope['conversation_id'].startswith('public:'):
            raise ValueError('Prepare game-night cards in an allowed server channel.')
        values = local_times.splitlines()
        slots = [local_timestamp(value.strip(), timezone) for value in values]
        if not 2 <= len(slots) <= 4 or len(set(slots)) != len(slots):
            raise ValueError('Choose two to four distinct future time options.')
        if not title.strip() or len(title) > 100 or redact(title) != title:
            raise ValueError('Keep the game-night title within 100 characters without credentials.')
        if title.casefold() not in request_text.casefold():
            raise ValueError('Use an activity title from the organizer’s current message. Ask them to supply it rather than saving other members’ context.')
        payload = digest(scope, revision, title, local_times, timezone, request_text)
        with self.store.connection() as db:
            db.execute('BEGIN IMMEDIATE')
            self.prune(db)
            Workspace.revision(db, scope['user_id'], revision)
            old = db.execute('SELECT id,payload FROM fri_plans WHERE source_id=?', (source.id,)).fetchone()
            if old:
                if old['payload'] != payload:
                    raise ValueError('This message already prepared another plan. Send a fresh message to change it.')
                return self.plan_row(db, old['id'], scope)
            if db.execute("SELECT COUNT(*) FROM fri_plans WHERE user_id=? AND state IN ('pending','open','finalized')", (scope['user_id'],)).fetchone()[0] >= 2 or db.execute("SELECT COUNT(*) FROM fri_plans WHERE state IN ('pending','open','finalized')").fetchone()[0] >= 10:
                raise ValueError('Limit: two active plans per organizer and ten per server. Cancel an old plan first.')
            item, now = uuid.uuid4().hex, time.time()
            db.execute('INSERT INTO fri_plans(id,guild_id,user_id,channel_id,title,slots,timezone,state,revision,source_id,payload,created,expires) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)',
                       (item, scope['guild_id'], scope['user_id'], source.channel_id, title, json.dumps(slots), timezone, 'pending', revision, source.id, payload, now, max(slots)+86400))
            return self.plan_row(db, item, scope)

    def plan_decide(self, item, scope, source, revision, decision, preview_id):
        fresh(source, scope, interaction=True)
        with self.store.connection() as db:
            db.execute('BEGIN IMMEDIATE')
            self.prune(db)
            Workspace.revision(db, scope['user_id'], revision)
            row = self.plan_row(db, item, scope)
            if not row['preview_id'] or row['preview_id'] != preview_id:
                raise ValueError('Use the original game-night card.')
            payload = digest(item, scope['user_id'], decision, preview_id)
            old = db.execute('SELECT payload FROM fri_social_events WHERE event_id=?', (source.id,)).fetchone()
            if old:
                if old[0] != payload:
                    raise ValueError('This interaction already performed a different action.')
                return row
            organizer = row['user_id'] == scope['user_id']
            if decision == 'publish' and organizer and row['state'] == 'pending':
                db.execute("UPDATE fri_plans SET state='open' WHERE id=?", (item,))
            elif decision == 'cancel' and organizer and row['state'] in ('pending', 'open', 'finalized'):
                db.execute("UPDATE fri_plans SET state='cancelled' WHERE id=?", (item,))
            elif decision.startswith('final') and organizer and row['state'] == 'open' and decision[5:].isdigit() and int(decision[5:]) < len(row['slots']):
                chosen = int(decision[5:])
                if row['slots'][chosen] <= time.time():
                    raise ValueError('That time has passed. Choose a future option.')
                db.execute("UPDATE fri_plans SET state='finalized',selected=? WHERE id=?", (chosen, item))
            elif ((decision.startswith('vote') and row['state'] == 'open' and decision[4:].isdigit() and int(decision[4:]) < len(row['slots'])) or (decision in ('going', 'maybe', 'cannot') and row['state'] == 'finalized')):
                vote = db.execute('SELECT * FROM fri_plan_votes WHERE plan_id=? AND user_id=?', (item, scope['user_id'])).fetchone()
                if not vote and db.execute('SELECT COUNT(*) FROM fri_plan_votes WHERE plan_id=?', (item,)).fetchone()[0] >= 100:
                    raise ValueError('This plan has reached its participant limit.')
                available, rsvp = (json.loads(vote['available']), vote['rsvp']) if vote else ([], '')
                if decision.startswith('vote'):
                    chosen = int(decision[4:])
                    if row['slots'][chosen] <= time.time():
                        raise ValueError('That time has passed.')
                    available = [i for i in available if i != chosen] if chosen in available else available+[chosen]
                else:
                    rsvp = decision
                db.execute('INSERT INTO fri_plan_votes VALUES (?,?,?,?) ON CONFLICT(plan_id,user_id) DO UPDATE SET available=excluded.available,rsvp=excluded.rsvp', (item, scope['user_id'], json.dumps(sorted(available)), rsvp))
            else:
                raise ValueError('That action is unavailable; only the organizer can publish, finalize or cancel.')
            db.execute('INSERT INTO fri_social_events VALUES (?,?,?,?,?)', (source.id, item, scope['user_id'], payload, time.time()))
            return self.plan_row(db, item, scope)
