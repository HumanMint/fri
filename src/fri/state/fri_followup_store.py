"""Local, opt-in storage for a narrowly scoped follow-up; no delivery authority."""

import datetime as dt
import re
import time
import uuid


def initialize(db):
    db.execute('CREATE TABLE IF NOT EXISTS followup_consent (user_id TEXT PRIMARY KEY, started REAL NOT NULL)')
    db.execute('CREATE TABLE IF NOT EXISTS followup_pending ('
               'turn_id INTEGER PRIMARY KEY REFERENCES chat_turns(id) ON DELETE CASCADE, '
               'answer_key TEXT NOT NULL, guild_id TEXT NOT NULL, channel_id TEXT NOT NULL, '
               'user_id TEXT NOT NULL, source_id TEXT NOT NULL, source_version TEXT NOT NULL, revision INTEGER NOT NULL, '
               'event TEXT NOT NULL, event_at REAL NOT NULL, expires_at REAL NOT NULL, claim TEXT)')
    db.execute('CREATE TABLE IF NOT EXISTS followup_spent ('
               'user_id TEXT NOT NULL, event TEXT NOT NULL, event_at REAL NOT NULL, spent_at REAL NOT NULL, '
               'source_id TEXT NOT NULL, PRIMARY KEY(user_id,event,event_at), UNIQUE(source_id))')
    db.execute('CREATE TABLE IF NOT EXISTS followup_channels (channel_id TEXT PRIMARY KEY, spent_at REAL NOT NULL)')


def control(db, user_id, action):
    if action not in ('on', 'off', 'clear'):
        raise ValueError('Invalid follow-up control')
    if action != 'on':
        db.execute('DELETE FROM followup_pending WHERE user_id=?', (user_id,))
    if action == 'off':
        db.execute('DELETE FROM followup_consent WHERE user_id=?', (user_id,))
    elif action == 'on':
        row = db.execute('SELECT enabled FROM personal_preferences WHERE user_id=?', (user_id,)).fetchone()
        if row is not None and not row['enabled']:
            raise ValueError('Turn memory on first')
        db.execute('INSERT OR IGNORE INTO followup_consent VALUES (?,?)', (user_id, time.time()))


def purge(db):
    """Run in the current database transaction before opening an older writer."""
    db.execute('DELETE FROM followup_pending')
    db.execute('DELETE FROM followup_consent')
    db.execute('DELETE FROM followup_spent')
    db.execute('DELETE FROM followup_channels')


def erase(db, user_id):
    control(db, user_id, 'off')
    db.execute('DELETE FROM followup_spent WHERE user_id=?', (user_id,))


def prune(db, now):
    db.execute('DELETE FROM followup_pending WHERE expires_at<=?', (now,))
    db.execute('DELETE FROM followup_spent WHERE spent_at<? AND event_at<?', (now - 3 * 86400, now - 7 * 86400))
    db.execute('DELETE FROM followup_channels WHERE spent_at<=?', (now - 86400,))


def capture(db, turn_id, source, revision, text, version, now):
    """Capture only a complete, explicit UTC disclosure on its real saved exchange."""
    match = re.fullmatch(r'i have (?:an? )?(exam|interview) at (\d{4}-\d\d-\d\d \d\d:\d\d) utc[.!]?',
                         text.strip(), re.IGNORECASE)
    if not match or not version or source.kind != 'discord_message':
        return
    try:
        event_at = dt.datetime.strptime(match[2], '%Y-%m-%d %H:%M').replace(tzinfo=dt.timezone.utc).timestamp()
    except ValueError:
        return
    row = db.execute('SELECT * FROM chat_turns WHERE id=?', (turn_id,)).fetchone()
    consent = db.execute('SELECT started FROM followup_consent WHERE user_id=?', (source.user_id,)).fetchone()
    if (not row or not row['answer_key'] or row['audience'] != 'server' or not row['channel_id'].startswith('public:') or
            row['user_id'] != source.user_id or row['guild_id'] != source.guild_id or
            row['channel_id'] != 'public:' + source.channel_id or not now < event_at < now + 7 * 86400 or
            not consent or source.timestamp().timestamp() <= consent['started']):
        return
    event = match[1].lower()
    if db.execute('SELECT 1 FROM followup_spent WHERE source_id=? OR '
                  '(user_id=? AND event=? AND CAST(event_at/86400 AS INTEGER)=?)',
                  (source.id, row['user_id'], event, int(event_at // 86400))).fetchone():
        return
    db.execute('INSERT INTO followup_spent VALUES (?,?,?,?,?)', (row['user_id'], event, event_at, 0, source.id))
    db.execute('INSERT INTO followup_pending VALUES (?,?,?,?,?,?,?,?,?,?,?,NULL)',
               (row['id'], row['answer_key'], row['guild_id'], source.channel_id, row['user_id'], source.id,
                version, revision, event, event_at, min(row['at'] + 7 * 86400, event_at + 7 * 86400)))


def claim(db, guild, channel, user, now=None):
    """Caller holds BEGIN IMMEDIATE and must independently check live source and access before use."""
    now = time.time() if now is None else now
    prune(db, now)
    if (db.execute('SELECT 1 FROM followup_spent WHERE user_id=? AND spent_at>?', (user, now - 3 * 86400)).fetchone()
            or db.execute('SELECT 1 FROM followup_channels WHERE channel_id=?', (channel,)).fetchone()):
        return None
    row = db.execute('SELECT p.* FROM followup_pending p JOIN followup_consent c ON c.user_id=p.user_id '
                     'JOIN chat_turns t ON t.id=p.turn_id AND t.answer_key=p.answer_key '
                     'LEFT JOIN chat_revisions r ON r.user_id=p.user_id '
                     'LEFT JOIN personal_preferences m ON m.user_id=p.user_id '
                     'WHERE p.guild_id=? AND p.channel_id=? AND p.user_id=? AND p.claim IS NULL '
                     'AND coalesce(r.revision,0)=p.revision AND coalesce(m.enabled,1)=1 '
                     'AND p.event_at<? AND p.expires_at>? ORDER BY p.event_at LIMIT 1',
                     (guild, channel, user, now, now)).fetchone()
    if not row:
        return None
    token = uuid.uuid4().hex
    db.execute('UPDATE followup_pending SET claim=? WHERE turn_id=?', (token, row['turn_id']))
    db.execute('UPDATE followup_spent SET spent_at=? WHERE user_id=? AND event=? AND event_at=?',
               (now, user, row['event'], row['event_at']))
    db.execute('INSERT OR REPLACE INTO followup_channels VALUES (?,?)', (channel, now))
    return {**dict(row), 'claim': token}


def current(db, token, now=None):
    now = time.time() if now is None else now
    return db.execute('SELECT p.* FROM followup_pending p JOIN followup_consent c ON c.user_id=p.user_id '
                      'JOIN chat_turns t ON t.id=p.turn_id AND t.answer_key=p.answer_key '
                      'LEFT JOIN chat_revisions r ON r.user_id=p.user_id '
                      'LEFT JOIN personal_preferences m ON m.user_id=p.user_id '
                      'WHERE p.claim=? AND p.event_at<? AND p.expires_at>? '
                      'AND coalesce(r.revision,0)=p.revision AND coalesce(m.enabled,1)=1',
                      (token, now, now)).fetchone()
