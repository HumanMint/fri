"""Authenticated, expiring, at-most-once handoff from Fri to the Gene runtime."""

import hashlib
import json
import time
import uuid

from .fri_context import ChatSource
from .gene_controls import COMMANDS, CORRECTION_SECONDS, arguments


def initialize(db):
    db.executescript('''
        CREATE TABLE IF NOT EXISTS gene_controls (
            id TEXT PRIMARY KEY, user_id TEXT NOT NULL, created REAL NOT NULL,
            state TEXT NOT NULL, payload TEXT NOT NULL, lease TEXT NOT NULL DEFAULT '',
            result TEXT NOT NULL DEFAULT '{}'
        );
        CREATE TABLE IF NOT EXISTS gene_control_catalog (id INTEGER PRIMARY KEY, at REAL, actions TEXT);
        CREATE TABLE IF NOT EXISTS gene_runtime_health (id INTEGER PRIMARY KEY, at REAL, body TEXT);
        CREATE TABLE IF NOT EXISTS gene_control_origins (id TEXT PRIMARY KEY, created REAL NOT NULL);
    ''')
    # Older rows copied the whole clarification, including an assistant question that could
    # quote another member. Keep only the member-authored authorization fields.
    for row in db.execute('''SELECT id,payload FROM gene_controls WHERE payload LIKE '%"continuation"%' ''').fetchall():
        payload = json.loads(row[1])
        if isinstance(payload.get('continuation'), dict):
            payload['continuation'] = continuation_fields(payload['continuation'])
            db.execute('UPDATE gene_controls SET payload=? WHERE id=?', (json.dumps(payload), row[0]))


MESSAGE_COMMANDS = 8  # Commands one message can carry.
CONTINUATION_FIELDS = ('goal', 'source', 'request_text', 'revision', 'burst')


def continuation_fields(pending):
    """What the runtime needs to authorize a continuation; never the assistant's question."""
    return {key: pending[key] for key in CONTINUATION_FIELDS if key in pending}


def source_key(guild, source_id):
    return hashlib.sha256((guild+':'+source_id).encode()).hexdigest()


def source_used(db, guild, source_id):
    """Keep execution dedupe independent of retained user text and privacy settings."""
    key = source_key(guild, source_id)
    return bool(db.execute('SELECT 1 FROM gene_controls WHERE id=? UNION ALL '
                           'SELECT 1 FROM gene_control_origins WHERE id=? LIMIT 1', (key, key)).fetchone())


def correction_selection(db, user, guild, conversation):
    """The latest finished play in the window and whether its correction marker is present."""
    for row in db.execute('SELECT id,payload FROM gene_controls WHERE user_id=? AND created>? AND state=? '
                          'ORDER BY created DESC', (user, time.time()-CORRECTION_SECONDS, 'finished')):
        payload = json.loads(row['payload'])
        if (payload.get('action') == 'play' and payload.get('guild_id') == guild and
                payload.get('conversation_id') == conversation):
            used = db.execute('SELECT 1 FROM gene_control_origins WHERE id=?',
                              (source_key(guild, 'correction:'+row['id']),)).fetchone()
            return (row['id'], bool(used))
    return (None, False)


def correctable(db, user, guild, conversation):
    selected, used = correction_selection(db, user, guild, conversation)
    return None if used else selected


class Controls:
    def __init__(self, store):
        self.store = store

    def catalog(self):
        with self.store.connection() as db:
            row = db.execute('SELECT at,actions FROM gene_control_catalog WHERE id=1').fetchone()
            return json.loads(row['actions']) if row and row['at'] > time.time()-20 else []

    def heartbeat(self, body):
        if body['started'] > time.time()+5:
            raise ValueError('Runtime start cannot be in the future')
        with self.store.connection() as db:
            db.execute('INSERT OR REPLACE INTO gene_runtime_health VALUES (1,?,?)',
                       (time.time(), json.dumps(body)))

    def health(self):
        """Controller-side evidence, available even when Gene cannot execute commands."""
        now = time.time()
        with self.store.connection() as db:
            row = db.execute('SELECT * FROM gene_runtime_health WHERE id=1').fetchone()
            poll = db.execute('SELECT at FROM gene_control_catalog WHERE id=1').fetchone()
        age = max(0, int(now-row['at'])) if row else None
        poll_age = max(0, int(now-poll['at'])) if poll else None
        report = json.loads(row['body']) if row else {}
        responsive = (age is not None and age < 30 and report.get('guild_connected') is True
                      and report.get('controls_running') is True and poll_age is not None and poll_age < 20)
        return {'checked_at': now, 'heartbeat_age_seconds': age, 'command_poll_age_seconds': poll_age,
                'responsive': responsive, 'runtime': report,
                'limits': 'A fresh heartbeat and command poll do not prove a command completed or audio is audible. '
                          'A stale poll may mean a command is busy. No shell, process logs, or restart access.'}

    def correctable(self, user, guild, conversation):
        """Whether a correction ("not that one, X") would find a play of theirs to put right here now."""
        with self.store.connection() as db:
            return correctable(db, user, guild, conversation) is not None

    def receipt(self, row):
        """The single projection shared by selection and exact-row recheck."""
        payload = json.loads(row['payload'])
        receipt = {'at': row['created'], 'action': payload['action'], 'argument': payload['argument'],
            'grounded': bool(payload.get('grounded')), 'state': row['state'],
            'channel_id': payload['target_channel_id'], 'result': self._result(row)}
        if receipt['result'].get('output'):
            receipt['result']['output'] = receipt['result']['output'][:1000]
        return receipt

    def recent_rows(self, user, guild, conversation, db=None):
        if db is None:
            with self.store.connection() as db:
                return self.recent_rows(user, guild, conversation, db)
        rows = db.execute('SELECT * FROM gene_controls WHERE user_id=? AND created>? '
                          'ORDER BY created DESC LIMIT 30', (user, time.time()-86400)).fetchall()
        selected = []
        for row in rows:
            payload = json.loads(row['payload'])
            if payload.get('guild_id') != guild or payload.get('conversation_id') != conversation:
                continue
            selected.append((row, self.receipt(row)))
            if len(selected) == 3:
                break
        return selected

    def recent(self, user, guild, conversation):
        """Small dated receipts, scoped like the original command and erased with chats."""
        return [receipt for _, receipt in self.recent_rows(user, guild, conversation)]

    def recent_state(self, user, guild, conversation):
        """The receipts and whether a correction would find a play, in one connection (none to ask when no receipt)."""
        with self.store.connection() as db:
            rows = self.recent_rows(user, guild, conversation, db)
            return {'receipts': [receipt for _, receipt in rows],
                    'correctable': bool(rows) and correctable(db, user, guild, conversation) is not None}

    def enqueue(self, body):
        source = ChatSource.model_validate(body['source']).check(body['guild_id'], body['conversation_id'], body['user_id'])
        if source.kind != 'discord_message' or not -5 <= time.time()-source.timestamp().timestamp() <= 300:
            raise ValueError('Gene needs a fresh Discord message request')
        arguments(body['action'], body['argument'])
        keys = [source_key(body['guild_id'], f'{source.id}:{n}' if n else source.id) for n in range(MESSAGE_COMMANDS)]
        with self.store.connection() as db:
            db.execute('BEGIN IMMEDIATE')
            slots = {row['id']: json.loads(row['payload']) for row in db.execute(
                f"SELECT id,payload FROM gene_controls WHERE id IN ({','.join('?'*len(keys))})", keys)}
            for key, old in slots.items():
                if old.get('action') == body['action'] and (old['argument'].casefold().split() == body['argument'].casefold().split() or
                                                            body['action'] == 'volume' and int(old['argument']) == int(body['argument'])):
                    return {'id': key}  # Never enqueue the same command of a message twice, even after a timeout.
            turn = body.get('turn')  # Only the turn that queued a message's first command adds to it: never a replay.
            if slots and (not turn or len(slots) == len(keys) or body.get('continuation_id') or body.get('burst_origin') or
                          any(old.get('turn') != turn or old.get('continuation') for old in slots.values())):
                raise ValueError('This request was already handled')
            identifier = next(key for key in keys if key not in slots)
            if not slots and source_used(db, body['guild_id'], source.id):
                raise ValueError('This request was already handled')
            row = db.execute('SELECT revision FROM chat_revisions WHERE user_id=?', (body['user_id'],)).fetchone()
            if body['revision'] != (row[0] if row else 0):
                raise ValueError('Conversation changed before the action could start')
            from .fri_pending import clear, completion, read
            pending = read(db, body['guild_id'], body['conversation_id'], body['user_id'], body['revision'])
            if body.get('burst_origin'):
                from .fri_conversation import burst_continuation
                burst = burst_continuation(body['burst_origin'], body['source'], body['request_text'],
                    body['action'], body['argument'], body['revision'], body.get('addressed_bot_id', ''))
                if not burst or (pending and pending['source']['id'] != burst['source']['id']):
                    raise ValueError('That split request is no longer valid. Send a complete request.')
                pending = burst
            body = {k: v for k, v in body.items() if k not in ('continuation', 'correction_of')}
            if body.get('continuation_id') or body.get('burst_origin'):  # An answer to Fri's question, or the rest of a split request.
                if (not pending or body.get('continuation_id') != pending['source']['id'] or
                        not completion(pending, body['request_text'], body['action'], body['argument'],
                                       body['source'], body['guild_id'], body['conversation_id'],
                                       body['user_id'], body['revision'], body.get('addressed_bot_id', ''))):
                    raise ValueError('Answer the current song question in this conversation, or ask for the song again')
                if source_used(db, body['guild_id'], pending['source']['id']):
                    raise ValueError('This request was already handled')
                body['continuation'] = continuation_fields(pending)
            elif body['action'] == 'play' and not slots and (prior := correctable(db, body['user_id'], body['guild_id'], body['conversation_id'])):
                body['correction_of'] = prior  # Pinned Gene still needs this marker to run a correction.
            if not slots and db.execute('SELECT 1 FROM gene_controls WHERE user_id=? AND created>?', (body['user_id'], time.time()-3)).fetchone():
                raise ValueError('Give Gene a moment before another action')
            db.execute('INSERT INTO gene_controls(id,user_id,created,state,payload) VALUES (?,?,?,?,?)',
                       (identifier, body['user_id'], time.time(), 'queued', json.dumps(body)))
            if body.get('continuation'):
                db.execute('INSERT INTO gene_control_origins VALUES (?,?)',
                           (source_key(body['guild_id'], pending['source']['id']), time.time()))
            if body.get('correction_of'):
                db.execute('INSERT INTO gene_control_origins VALUES (?,?)',
                           (source_key(body['guild_id'], 'correction:'+body['correction_of']), time.time()))
            clear(db, body['guild_id'], body['conversation_id'], body['user_id'])
        return {'id': identifier}

    def poll(self, available):
        with self.store.connection() as db:
            db.execute('BEGIN IMMEDIATE')
            db.execute('INSERT OR REPLACE INTO gene_control_catalog VALUES (1,?,?)',
                       (time.time(), json.dumps([a for a in available if a in COMMANDS])))
            db.execute('DELETE FROM gene_controls WHERE created<?', (time.time()-86400,))
            db.execute('DELETE FROM gene_control_origins WHERE created<?', (time.time()-86400,))
            db.execute("UPDATE gene_controls SET state='expired',result=? WHERE state='queued' AND created<?",
                       (json.dumps({'blocked': 'Gene did not start the request in time; nothing was run.'}), time.time()-30))
            row = db.execute("SELECT * FROM gene_controls WHERE state='queued' ORDER BY created LIMIT 1").fetchone()
            if not row:
                return None
            lease = uuid.uuid4().hex
            db.execute("UPDATE gene_controls SET state='claimed',lease=? WHERE id=?", (lease, row['id']))
            return {'id': row['id'], 'lease': lease, **json.loads(row['payload'])}

    def start(self, identifier, lease):
        with self.store.connection() as db:
            db.execute('BEGIN IMMEDIATE')
            row = db.execute('SELECT * FROM gene_controls WHERE id=? AND lease=?', (identifier, lease)).fetchone()
            if not row or row['state'] != 'claimed' or row['created'] < time.time()-45:
                raise ValueError('That action expired or was already started')
            body = json.loads(row['payload'])
            current = db.execute('SELECT revision FROM chat_revisions WHERE user_id=?', (row['user_id'],)).fetchone()
            if body['revision'] != (current[0] if current else 0):
                raise ValueError('Conversation was cleared before Gene started')
            db.execute("UPDATE gene_controls SET state='running' WHERE id=?", (identifier,))

    def finish(self, identifier, lease, result):
        with self.store.connection() as db:
            db.execute("UPDATE gene_controls SET state='finished',result=? WHERE id=? AND lease=? AND state IN ('claimed','running')",
                       (json.dumps(result), identifier, lease))

    def result(self, identifier, user, guild, conversation):
        with self.store.connection() as db:
            row = db.execute('SELECT * FROM gene_controls WHERE id=? AND user_id=?', (identifier, user)).fetchone()
            if not row:
                raise KeyError('Action not found')
            payload = json.loads(row['payload'])
            if payload['guild_id'] != guild or payload['conversation_id'] != conversation:
                raise ValueError('Action belongs to another conversation')
            return self._result(row)

    def _result(self, row):
        if row['state'] in ('finished', 'expired'):
            return {'done': True, **json.loads(row['result'])}
        if row['state'] in ('claimed', 'running'):
            with self.store.connection() as db:
                report = db.execute('SELECT body FROM gene_runtime_health WHERE id=1').fetchone()
            if report and json.loads(report['body'])['started'] > row['created']:
                return {'done': True, 'uncertain': 'Gene restarted after accepting this request; its outcome was not '
                        'confirmed. Do not retry automatically or claim success.'}
        if row['created'] < time.time()-115:
            return {'done': True, 'uncertain': 'Gene has not confirmed the outcome. Do not retry automatically or claim success.'}
        return {'done': False}
