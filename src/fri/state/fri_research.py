"""Short-lived public research receipts, scoped to one member and conversation."""

import datetime as dt
import json
import sqlite3
import time

from pydantic import BaseModel, ConfigDict, Field, model_validator

from .web_policy import public_query, public_url

REQUEST_TTL = 600


class ResearchReceipt(BaseModel):
    model_config = ConfigDict(extra='forbid')
    query: str = Field(min_length=3, max_length=240)
    answer: str = Field(min_length=1, max_length=3500)
    sources: list[str] = Field(min_length=1, max_length=8)
    checked_at: str = Field(max_length=50)

    @model_validator(mode='after')
    def valid_sources(self):
        if not all(public_url(url) for url in self.sources):
            raise ValueError('Research receipts need public provider source URLs')
        if dt.datetime.fromisoformat(self.checked_at).tzinfo is None:
            raise ValueError('Research receipts need a timezone')
        return self


def initialize(db):
    db.execute('CREATE TABLE IF NOT EXISTS web_research (id INTEGER PRIMARY KEY, '
               'guild_id TEXT,user_id TEXT,channel_id TEXT,created REAL,receipt TEXT)')
    if 'sources' not in {row[1] for row in db.execute('PRAGMA table_info(web_research)')}:
        # The member's own messages the research came from, a JSON list of IDs, so it goes when one is withdrawn.
        # NULL is unknown: saved before this, or by an older controller; such a receipt only expires.
        try:
            db.execute('ALTER TABLE web_research ADD COLUMN sources TEXT')
        except sqlite3.OperationalError as error:  # Another start, at the same time, added it first.
            if 'duplicate column name' not in str(error):
                raise
    db.execute('CREATE TABLE IF NOT EXISTS web_requests (guild_id TEXT, channel_id TEXT, user_id TEXT, '
               'source_id TEXT, revision INTEGER, created REAL, query TEXT, '
               'PRIMARY KEY(guild_id,channel_id,user_id,source_id))')
    # The messages a permit's query was taken from, apart from web_requests: an older controller adds permits by
    # position, so that table keeps its columns. A permit an older controller made has none here, and expires.
    db.execute('CREATE TABLE IF NOT EXISTS web_request_sources (guild_id TEXT, channel_id TEXT, user_id TEXT, '
               'source_id TEXT, created REAL, sources TEXT, PRIMARY KEY(guild_id,channel_id,user_id,source_id))')


def start(store, guild, conversation, user, revision, source, text, query, *, mention=None):
    """A receipt permit for one genuine turn; never a command permission."""
    from .fri_context import ChatSource
    from .fri_pending import read, research_query
    event = ChatSource.model_validate(source).check(guild, conversation, user)
    if not -5 <= time.time()-event.timestamp().timestamp() <= 300:
        raise ValueError('Research needs a fresh request')
    with store.connection() as db:
        db.execute('BEGIN IMMEDIATE')
        if mention:
            from .fri_mentions import check
            check(db, mention, write=True, text=text)
        row = db.execute('SELECT revision FROM chat_revisions WHERE user_id=?', (user,)).fetchone()
        if revision != (row[0] if row else 0):
            raise ValueError('Conversation changed before research started')
        if store.taken_back(db, guild, user, [event.id]):  # Withdrawn since Fri saved an exchange with it (gene #90).
            raise ValueError('That message was edited or deleted before research started')
        # Nor one sent before the member last turned memory off (Sol round 1 of #234, B2).
        from .fri_memory_store import before_erasure
        if before_erasure(db, user, event):
            raise ValueError('That message was sent before memory was last turned off')
        # A mention invitation never inherits authority from a channel's older
        # configured-scope clarification, even if the same database row remains.
        pending = None if mention else read(db, guild, conversation, user, revision)
        valid = research_query(query, text, pending) == query
        if pending and pending.get('goal') == 'web' and '; clarification: ' in query:
            valid = research_query(query.split('; clarification: ', 1)[1], text, pending) == query
        # Or their own earlier message here, a "look again" (never with a mention's invitation).
        earlier = [] if mention else earlier_sources(store, db, guild, conversation, user, revision, query)
        valid = valid or bool(earlier)
        if not valid:
            raise ValueError('Research needs the current public question, its pending clarification, '
                             'or the member\'s own earlier message here')
        db.execute('DELETE FROM web_requests WHERE created<?', (time.time()-REQUEST_TTL,))
        db.execute('DELETE FROM web_request_sources WHERE created<?', (time.time()-REQUEST_TTL,))
        old = db.execute('SELECT query,revision FROM web_requests WHERE guild_id=? AND channel_id=? '
                         'AND user_id=? AND source_id=?', (guild, conversation, user, event.id)).fetchone()
        if old:
            if old['query'] != query or old['revision'] != revision:
                raise ValueError('This research turn already has a different topic')
            return {'ok': True}
        db.execute('INSERT INTO web_requests VALUES (?,?,?,?,?,?,?)',
                   (guild, conversation, user, event.id, revision, time.time(), query))
        # Every message the query came from, so withdrawing any one revokes it: this one, an earlier one it looks
        # again at, and the one whose pending question it answers (its topic).
        came_from = [event.id, *earlier]
        if pending and pending.get('goal') == 'web' and query.split('; clarification: ', 1)[0] == pending['topic']:
            came_from += turn_messages(db, guild, conversation, user, pending['source']['id'])
        db.execute('INSERT OR REPLACE INTO web_request_sources VALUES (?,?,?,?,?,?)',
                   (guild, conversation, user, event.id, time.time(), json.dumps(distinct(came_from))))
    return {'ok': True}


def earlier_sources(store, db, guild, conversation, user, revision, query):
    """The IDs of every message of the member's own saved turns in this conversation that the query is an exact public
    excerpt of, a burst's each, as Fri's context holds them: never Fri's reply, another member's words, or a turn with
    a message withdrawn or sent before memory was last turned off."""
    from .fri_context import ChatSource
    from .fri_memory_store import before_erasure
    found = []
    if not store._privacy_state(db, user)[1]:  # Memory off: nothing of theirs is held to look again at.
        return found
    for row in db.execute("SELECT input,source,burst,speaker_revision,at FROM chat_turns WHERE guild_id=? AND "
                          'channel_id=? AND user_id=? ORDER BY id DESC LIMIT 6', (guild, conversation, user)):
        if row['speaker_revision'] != revision or row['at'] < time.time()-7*86400 or not row['source']:
            continue
        try:
            said = [ChatSource.model_validate_json(row['source']).check(guild, conversation, user),
                    *(ChatSource.model_validate(item['source']).check(guild, conversation, user)
                      for item in json.loads(row['burst'] or '[]'))]
        except (ValueError, TypeError, KeyError):
            continue
        ids = distinct(event.id for event in said)
        if (public_query(query, row['input']) and not store.taken_back(db, guild, user, ids)
                and not store.deleted_anywhere(db, guild, ids)
                and not any(before_erasure(db, user, event) for event in said)):
            found += ids
    return distinct(found)


def turn_messages(db, guild, conversation, user, message):
    """A saved turn's messages by its final one: it and its burst's, or only it once the turn's gone."""
    row = db.execute("SELECT burst FROM chat_turns WHERE guild_id=? AND channel_id=? AND user_id=? "
                     "AND json_extract(NULLIF(source,''),'$.id')=?", (guild, conversation, user, message)).fetchone()
    return distinct([message, *(item['source']['id'] for item in json.loads(row['burst'] or '[]'))] if row else [message])


def distinct(messages):
    return list(dict.fromkeys(str(message) for message in messages if message))


def permit_sources(db, guild, conversation, user, source):
    """The messages an open permit for this turn was taken from; [] for none, or one an older controller made."""
    row = db.execute('SELECT sources FROM web_request_sources WHERE guild_id=? AND channel_id=? AND user_id=? '
                     'AND source_id=?', (guild, conversation, user, source)).fetchone()
    return json.loads(row[0]) if row else []


def naming(db, guild, messages):
    """Whether a saved receipt or an open permit names any of these messages."""
    return any(db.execute(
        'SELECT 1 FROM web_research WHERE guild_id=? AND instr(sources,?)>0 UNION ALL SELECT 1 FROM web_requests '
        'WHERE guild_id=? AND source_id=? UNION ALL SELECT 1 FROM web_request_sources WHERE guild_id=? AND '
        'instr(sources,?)>0 LIMIT 1', (guild, json.dumps(message), guild, message, guild, json.dumps(message))
    ).fetchone() for message in distinct(messages))


def withdraw(db, guild, messages, user=None):
    """Research that came from any of these messages goes, by ID: a saved receipt naming one, and an open permit
    asked by one or taken from one. user: only that member's; None, anyone's (a Discord ID names one message). A
    receipt or permit from an older controller names none, and expires."""
    mine, who = ('', ()) if user is None else (' AND user_id=?', (user,))
    for message in distinct(messages):
        key = json.dumps(message)
        db.execute(f'DELETE FROM web_research WHERE guild_id=?{mine} AND instr(sources,?)>0', (guild, *who, key))
        db.execute(f'DELETE FROM web_requests WHERE guild_id=?{mine} AND (source_id=? OR EXISTS (SELECT 1 FROM '
                   'web_request_sources s WHERE s.guild_id=web_requests.guild_id AND s.channel_id=web_requests.channel_id '
                   'AND s.user_id=web_requests.user_id AND s.source_id=web_requests.source_id AND instr(s.sources,?)>0))',
                   (guild, *who, message, key))
        db.execute(f'DELETE FROM web_request_sources WHERE guild_id=?{mine} AND (source_id=? OR instr(sources,?)>0)',
                   (guild, *who, message, key))


def authorized_receipt(db, guild, conversation, user, revision, source, query):
    if not source:
        return False
    return bool(db.execute('SELECT 1 FROM web_requests WHERE guild_id=? AND channel_id=? AND user_id=? '
        'AND source_id=? AND revision=? AND query=? AND created>?',
        (guild, conversation, user, source.id, revision, query, time.time()-REQUEST_TTL)).fetchone())
