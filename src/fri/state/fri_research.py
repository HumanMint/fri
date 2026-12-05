"""Short-lived public research receipts, scoped to one member and conversation."""

import datetime as dt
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
    db.execute('CREATE TABLE IF NOT EXISTS web_requests (guild_id TEXT, channel_id TEXT, user_id TEXT, '
               'source_id TEXT, revision INTEGER, created REAL, query TEXT, '
               'PRIMARY KEY(guild_id,channel_id,user_id,source_id))')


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
        valid = valid or (not mention and said_earlier(store, db, guild, conversation, user, revision, query))
        if not valid:
            raise ValueError('Research needs the current public question, its pending clarification, '
                             'or the member\'s own earlier message here')
        db.execute('DELETE FROM web_requests WHERE created<?', (time.time()-REQUEST_TTL,))
        old = db.execute('SELECT query,revision FROM web_requests WHERE guild_id=? AND channel_id=? '
                         'AND user_id=? AND source_id=?', (guild, conversation, user, event.id)).fetchone()
        if old:
            if old['query'] != query or old['revision'] != revision:
                raise ValueError('This research turn already has a different topic')
            return {'ok': True}
        db.execute('INSERT INTO web_requests VALUES (?,?,?,?,?,?,?)',
                   (guild, conversation, user, event.id, revision, time.time(), query))
    return {'ok': True}


def said_earlier(store, db, guild, conversation, user, revision, query):
    """An exact public excerpt of one of the member's own saved messages in this conversation, as Fri's context holds
    them: never Fri's reply, another member's words, or a message withdrawn or sent before memory was last turned off."""
    from .fri_context import ChatSource
    from .fri_memory_store import before_erasure
    if not store._privacy_state(db, user)[1]:  # Memory off: nothing of theirs is held to look again at.
        return False
    for row in db.execute("SELECT input,source,speaker_revision,at FROM chat_turns WHERE guild_id=? AND channel_id=? "
                          'AND user_id=? ORDER BY id DESC LIMIT 6', (guild, conversation, user)):
        if row['speaker_revision'] != revision or row['at'] < time.time()-7*86400 or not row['source']:
            continue
        try:
            earlier = ChatSource.model_validate_json(row['source']).check(guild, conversation, user)
        except ValueError:
            continue
        if (public_query(query, row['input'])
                and not store.taken_back(db, guild, user, [earlier.id])
                and not store.deleted_anywhere(db, guild, [earlier.id]) and not before_erasure(db, user, earlier)):
            return True
    return False


def authorized_receipt(db, guild, conversation, user, revision, source, query):
    if not source:
        return False
    return bool(db.execute('SELECT 1 FROM web_requests WHERE guild_id=? AND channel_id=? AND user_id=? '
        'AND source_id=? AND revision=? AND query=? AND created>?',
        (guild, conversation, user, source.id, revision, query, time.time()-REQUEST_TTL)).fetchone())
