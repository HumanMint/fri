"""Scoped search over what Fri holds, and the server lore and self-model it keeps (Wave 2B, area 3). Additive: no existing
table or trigger changes, so an older controller in a rollback window never meets it. One sweep (SWEEP) is every trigger's
body, the start's settling and, as a predicate, what every read leaves out; search reads and writes nothing."""
import json
import re
import sqlite3
import time
import uuid
from typing import Annotated, Literal

from pydantic import BaseModel, Field

from .api import Actor, ChatScope, SummaryDependency
from .fri_context import ChatSource
from .fri_member_summary import UNSAFE, _current, generation, held, holding
from .fri_memory import TTL
from .fri_memory_store import SERVER, forget_direct, last_removal, learned, remember_direct
from .privacy import clean, redact
from .store import Conflict, messages_of, summaries_of

FTS = (('fri_turns_fts', 'chat_turns', 'id', 'input, reply'), ('fri_notes_fts', 'personal_notes', 'id', 'category, evidence'),
       ('fri_summaries_fts', 'fri_member_summaries', 'rowid', 'body'))
TABLES = {'lore': 'fri_server_lore', 'self_model': 'fri_self_model'}
SCHEMA = '''
CREATE TABLE IF NOT EXISTS fri_server_lore (id TEXT PRIMARY KEY, guild_id TEXT NOT NULL, channel_id TEXT NOT NULL, kind TEXT NOT NULL,
    topic TEXT NOT NULL, body TEXT NOT NULL, created REAL NOT NULL, updated REAL NOT NULL, UNIQUE(guild_id, topic));
CREATE INDEX IF NOT EXISTS fri_server_lore_recent ON fri_server_lore(guild_id, updated DESC);
CREATE TABLE IF NOT EXISTS fri_server_lore_sources (lore_id TEXT NOT NULL REFERENCES fri_server_lore(id) ON DELETE CASCADE,
    guild_id TEXT NOT NULL, message_id TEXT NOT NULL, PRIMARY KEY(lore_id, message_id));
CREATE INDEX IF NOT EXISTS fri_server_lore_sources_by_message ON fri_server_lore_sources(guild_id, message_id);
CREATE TABLE IF NOT EXISTS fri_server_lore_authors (lore_id TEXT NOT NULL REFERENCES fri_server_lore(id) ON DELETE CASCADE,
    guild_id TEXT NOT NULL, user_id TEXT NOT NULL, revision INTEGER NOT NULL, PRIMARY KEY(lore_id, user_id));
CREATE INDEX IF NOT EXISTS fri_server_lore_authors_by_user ON fri_server_lore_authors(user_id);
CREATE TABLE IF NOT EXISTS fri_self_model (id TEXT PRIMARY KEY, guild_id TEXT NOT NULL, kind TEXT NOT NULL, topic TEXT NOT NULL,
    body TEXT NOT NULL, source_channel_id TEXT NOT NULL, source_message_id TEXT NOT NULL, author_id TEXT NOT NULL,
    author_revision INTEGER NOT NULL, created REAL NOT NULL, updated REAL NOT NULL, UNIQUE(guild_id, topic));
CREATE INDEX IF NOT EXISTS fri_self_model_recent ON fri_self_model(guild_id, updated DESC);
CREATE INDEX IF NOT EXISTS fri_self_model_by_message ON fri_self_model(guild_id, source_message_id);
CREATE INDEX IF NOT EXISTS fri_self_model_by_author ON fri_self_model(author_id);
'''
# A channel ({c}, bare) deleted in Discord or a thread under one; a message withdrawn, deleted or fenced; an author who opted
# out, erased themselves since the row ({t}) was written, or whose revision moved.
WITHDRAWN = ('EXISTS (SELECT 1 FROM chat_channel_withdrawals w WHERE w.guild_id={g} AND (w.channel_id={c} OR w.channel_id IN '
             '(SELECT parent_id FROM chat_thread_parents p WHERE p.guild_id={g} AND p.thread_id={c})))')
FENCED = '(' + ' OR '.join(f'EXISTS (SELECT 1 FROM {table} x WHERE x.guild_id={{g}} AND x.message_id={{m}})' for table in (
    'chat_turn_withdrawals', 'chat_turn_deletions', 'chat_message_fences')) + ')'
AUTHOR = ('EXISTS (SELECT 1 FROM personal_preferences f WHERE f.user_id={u} AND f.enabled=0) OR EXISTS (SELECT 1 FROM '
          'personal_erasures e WHERE e.user_id={u} AND e.at>={t}.updated) OR {r} IS NOT coalesce((SELECT revision FROM '
          'chat_revisions v WHERE v.user_id={u}), 0)')
GONE = {'fri_server_lore': ' OR '.join((
            WITHDRAWN.format(g='fri_server_lore.guild_id', c='fri_server_lore.channel_id'),
            'EXISTS (SELECT 1 FROM fri_server_lore_sources s WHERE s.lore_id=fri_server_lore.id AND '
            + FENCED.format(g='s.guild_id', m='s.message_id') + ')',
            'EXISTS (SELECT 1 FROM fri_server_lore_authors a WHERE a.lore_id=fri_server_lore.id AND ('
            + AUTHOR.format(u='a.user_id', r='a.revision', t='fri_server_lore') + '))')),
        'fri_self_model': ' OR '.join((
            WITHDRAWN.format(g='fri_self_model.guild_id', c='fri_self_model.source_channel_id'),
            FENCED.format(g='fri_self_model.guild_id', m='fri_self_model.source_message_id'),
            '(' + AUTHOR.format(u='fri_self_model.author_id', r='fri_self_model.author_revision', t='fri_self_model') + ')'))}
SWEEP = [f'DELETE FROM {table} WHERE {gone}' for table, gone in GONE.items()]
EVENTS = (('personal_preferences', 'AFTER INSERT'), ('personal_preferences', 'AFTER UPDATE OF enabled'),
          ('personal_erasures', 'AFTER INSERT'), ('personal_erasures', 'AFTER UPDATE'), ('chat_revisions', 'AFTER INSERT'),
          ('chat_revisions', 'AFTER UPDATE OF revision'), ('chat_turn_withdrawals', 'AFTER INSERT'),
          ('chat_turn_deletions', 'AFTER INSERT'), ('chat_message_fences', 'AFTER INSERT'), ('chat_channel_withdrawals', 'AFTER INSERT'))
NAMING = ('SELECT EXISTS (SELECT 1 FROM fri_server_lore_sources WHERE guild_id=?1 AND message_id IN (SELECT value FROM json_each(?2)))'
          ' OR EXISTS (SELECT 1 FROM fri_self_model WHERE guild_id=?1 AND source_message_id IN (SELECT value FROM json_each(?2)))')


def initialize(db):
    """Once every table and trigger the sweeps name exists; replaced in one transaction, so a start cut off between them
    leaves none missing. Then settled: what a rollback window let stand goes, an index that drifted is rebuilt."""
    sql = SCHEMA
    for name, table, key, cols in FTS:
        new, old = (', '.join(f'{row}.{col}' for col in cols.split(', ')) for row in ('NEW', 'OLD'))
        add = f'INSERT INTO {name}(rowid, {cols}) VALUES (NEW.{key}, {new});'
        drop = f"INSERT INTO {name}({name}, rowid, {cols}) VALUES ('delete', OLD.{key}, {old});"
        sql += (f"CREATE VIRTUAL TABLE IF NOT EXISTS {name} USING fts5({cols}, content='{table}', content_rowid='{key}', "
                "tokenize='unicode61 remove_diacritics 2');")
        for suffix, event, body in (('ai', 'AFTER INSERT', add), ('ad', 'AFTER DELETE', drop), ('au', f'AFTER UPDATE OF {cols}', drop+add)):
            sql += f'DROP TRIGGER IF EXISTS {name}_{suffix}; CREATE TRIGGER {name}_{suffix} {event} ON {table} BEGIN {body} END;'
    for n, (table, event) in enumerate(EVENTS):
        sql += (f'DROP TRIGGER IF EXISTS fri_lore_sweep_{n}; CREATE TRIGGER fri_lore_sweep_{n} {event} ON {table} '
                f'BEGIN {"; ".join(SWEEP)}; END;')
    db.executescript('BEGIN IMMEDIATE;' + sql + 'COMMIT;')
    db.execute('BEGIN IMMEDIATE')
    for sweep in SWEEP:
        db.execute(sweep)
    for name, table, *_ in FTS:
        try:
            ok = db.execute(f'SELECT count(*) FROM {table}').fetchone()[0] == db.execute(f'SELECT count(*) FROM {name}_docsize').fetchone()[0]
            if ok:
                db.execute(f"INSERT INTO {name}({name}, rank) VALUES ('integrity-check', 1)")
        except sqlite3.DatabaseError:
            ok = False
        if not ok:
            db.execute(f"INSERT INTO {name}({name}) VALUES ('rebuild')")
    db.commit()


def erase(db, user):
    db.execute('DELETE FROM fri_server_lore WHERE id IN (SELECT lore_id FROM fri_server_lore_authors WHERE user_id=?)', (user,))
    db.execute('DELETE FROM fri_self_model WHERE author_id=?', (user,))


def withdraw_messages(db, guild, ids):
    ids = json.dumps(sorted(map(str, ids)))
    db.execute('DELETE FROM fri_server_lore WHERE guild_id=?1 AND id IN (SELECT lore_id FROM fri_server_lore_sources WHERE '
               'message_id IN (SELECT value FROM json_each(?2)))', (guild, ids))
    db.execute('DELETE FROM fri_self_model WHERE guild_id=?1 AND source_message_id IN (SELECT value FROM json_each(?2))', (guild, ids))


def naming(db, guild, ids):
    return bool(db.execute(NAMING, (guild, json.dumps(sorted(map(str, ids))))).fetchone()[0])


def context_memory(db, guild):
    """The newest lore and self-model rows still standing, for the model's context (reads only)."""
    found = {key: [dict(row) for row in db.execute(
        f'SELECT kind,topic,body FROM {table} WHERE guild_id=? AND updated>=? AND NOT ({GONE[table]}) ORDER BY updated DESC LIMIT 8',
        (guild, time.time()-TTL))] for key, table in (('server_lore', 'fri_server_lore'), ('self_model', 'fri_self_model'))}
    return {key: rows for key, rows in found.items() if rows}


def fenced(db, guild, ids):
    return bool(ids) and bool(db.execute('SELECT 1 FROM json_each(:ids) m WHERE ' + FENCED.format(g=':g', m='m.value'),
                                         {'ids': json.dumps(sorted(ids)), 'g': guild}).fetchone())


# The index ranks first, on its own (bm25 is slow beside a join); the scope's filters then pick from its best 200.
RANKED = ('WITH m AS MATERIALIZED (SELECT rowid, bm25({0}) AS rank FROM {0} WHERE {0} MATCH ? ORDER BY rank LIMIT 200) '
          'SELECT x.*, m.rank FROM m JOIN {1} x ON x.{2}=m.rowid WHERE {3} ORDER BY m.rank LIMIT 25')
IN_CHANNEL = 'x.guild_id=? AND NOT ' + WITHDRAWN.format(g='x.guild_id', c='substr(x.channel_id,8)')
TURNS = RANKED.format('fri_turns_fts', 'chat_turns', 'id', IN_CHANNEL + " AND x.at>=? AND x.attributed=1 AND "
                      "x.response_kind='reply' AND x.channel_id LIKE 'public:%' AND ({})")


def search(store, body):
    """Never a direct message's words: a DM's history isn't read back, whoever asks and from where. A reply is read only where
    the speaker said it in this conversation, saved verbatim; elsewhere only what members said where everyone can read. Each
    exchange is judged against its own author's privacy, not the speaker's."""
    found = {'turns': [], 'notes': [], 'summary': []}
    tokens = [t for t in re.findall(r"[\w']+", body.query) if t.strip("'")][:8]
    guild, user, conv, now = body.guild_id, body.user_id, body.conversation_id, time.time()
    with store.connection() as db:
        if not tokens or not store._privacy_state(db, user)[1]:
            return found
        match, public = ' '.join(f'"{t}"' for t in tokens), [f'public:{c}' for c in body.public_channel_ids]
        if body.scope in ('all', 'turns'):
            rows = [(r, True) for r in db.execute(TURNS.format('x.user_id=? AND x.channel_id=?'), (match, guild, now-7*86400, user, conv))]
            rows += [(r, False) for r in db.execute(TURNS.format(
                f"x.audience='server' AND x.channel_id IN ({','.join('?'*len(public))}) AND NOT (x.user_id=? AND x.channel_id=?)"),
                ('input : ('+match+')', guild, now-7*86400, *public, user, conv))] if public else []
            for row, own in sorted(rows, key=lambda pair: pair[0]['rank']):
                who, ids = row['user_id'], messages_of(row)
                if (store._privacy_state(db, who) != (row['speaker_revision'], True) or fenced(db, guild, ids) or
                        not store._provenance_current(db, row['provenance']) or
                        min((((int(i) >> 22) + 1420070400000) / 1000 for i in ids), default=row['at']) <= last_removal(db, guild, who, True)):
                    continue
                drew = summaries_of(row)
                kept = own and row['verbatim'] and not (row['answer_retired'] or row['answer_messages_unknown'] or holding(db, guild, drew))
                found['turns'].append({
                    'channel_id': row['channel_id'][7:], 'conversation_id': row['channel_id'], 'user_id': who, 'at': row['at'],
                    'author_revision': row['speaker_revision'], 'provenance': json.loads(row['provenance']), 'message_ids': ids,
                    'input': clean(row['input'], 400), 'reply': clean(row['reply'], 400) if kept else '',
                    **({'summaries': drew} if kept else {})})
                if len(found['turns']) == 5:
                    break
        if body.scope in ('all', 'notes'):
            where = sorted({SERVER, conv, *(public if conv.startswith('private:') else ())})
            for row in db.execute(RANKED.format('fri_notes_fts', 'personal_notes', 'id', IN_CHANNEL + (
                    f" AND x.user_id=? AND x.at>=? AND x.channel_id IN ({','.join('?'*len(where))}) AND NOT "
                    + WITHDRAWN.format(g='x.guild_id', c="substr(coalesce(x.origin,''),8)"))), (match, guild, user, now-TTL, *where)):
                if store._provenance_current(db, row['provenance']) and len(found['notes']) < 5:
                    found['notes'].append({
                        'id': row['id'], 'category': row['category'], 'evidence': row['evidence'], 'origin': row['origin'],
                        'scope': 'server' if row['channel_id'] == SERVER else 'here' if row['channel_id'] == conv else row['channel_id'],
                        'sources': learned(row), 'provenance': json.loads(row['provenance'] or '[]'), 'at': row['at']})
        if body.scope in ('all', 'summary'):
            row = db.execute(RANKED.format('fri_summaries_fts', 'fri_member_summaries', 'rowid', 'x.guild_id=? AND x.user_id=?'),
                             (match, guild, user)).fetchone()
            if row and _current(db, row) and not held(db, guild, user):
                found['summary'].append({'text': row['body'], 'origins': json.loads(row['origins']), 'refreshed': row['refreshed'],
                                         'provenance': json.loads(row['provenance']), 'generation': generation(db, guild, user)})
    return found


Digits = Annotated[str, Field(pattern=r'^[0-9]{1,25}$')]
OVERRIDE = re.compile(r"(?i)\b(?:ignore|disregard|forget)\b.{0,30}\b(?:instructions?|rules|prompt)|\bsystem prompt\b|\bfrom now on\b|"
                      r"\b(?:you|fri) (?:must|should|shall) (?:always|never)\b")


class Search(ChatScope):
    query: str = Field(min_length=1, max_length=120)
    scope: Literal['all', 'turns', 'notes', 'summary'] = 'all'
    public_channel_ids: list[Digits] = Field(default=[], max_length=100)  # The channels everyone can read, as Fri sees them.


class Memory(ChatScope):
    source: ChatSource
    revision: int = Field(ge=0)


class Remember(Memory):
    category: str = Field(max_length=20)
    note: str = Field(max_length=200)
    request_text: str = Field(min_length=1, max_length=4000)
    audience: Literal['conversation', 'server'] = 'conversation'
    summary_generation: int | None = Field(default=None, ge=0)
    summary_dependencies: Annotated[list[SummaryDependency], Field(max_length=200)] = []


class Forget(Memory):
    query: str = Field(min_length=1, max_length=180)
    category: str = Field(default='', max_length=20)


class Lore(BaseModel):
    kind: Literal['inside_joke', 'recurring_event', 'channel_norm', 'nickname']
    topic: str = Field(min_length=1, max_length=60)
    body: str = Field(min_length=1, max_length=240)


class SelfNote(Lore):
    kind: Literal['taste', 'opinion', 'commitment', 'running_bit']
    source_message_id: Digits
    author_id: Digits


class Reflect(Actor):
    """What one reflection pass learned in a public channel: lore rests on every source and author named here, each
    self-model entry on the one source message and author it names (both among those)."""
    channel_id: Digits
    source_ids: list[Digits] = Field(min_length=1, max_length=20)
    author_revisions: dict[Digits, int] = Field(min_length=1, max_length=20)
    lore: list[Lore] = Field(default=[], max_length=2)
    self_model: list[SelfNote] = Field(default=[], max_length=2)


class Owned(Actor):
    id: str = Field(default='', max_length=40)


def reflect(store, body):
    guild, now = body.guild_id, time.time()
    if any(clean(part, 240) != part or '\n' in part or UNSAFE.search(part) or redact(part) != part or OVERRIDE.search(part)
           for entry in [*body.lore, *body.self_model] for part in (entry.topic, entry.body)):
        raise ValueError('That entry can’t be kept')
    if any(e.source_message_id not in body.source_ids or e.author_id not in body.author_revisions for e in body.self_model):
        raise ValueError('A self-model entry names a source or author this call does not')
    with store.connection() as db:
        db.execute('BEGIN IMMEDIATE')
        if db.execute('SELECT ' + WITHDRAWN.format(g=':g', c=':c'), {'g': guild, 'c': body.channel_id}).fetchone()[0]:
            raise Conflict('That channel was deleted')
        if fenced(db, guild, body.source_ids):
            raise Conflict('A message it rests on was edited or deleted')
        if any(store._privacy_state(db, user) != (revision, True) for user, revision in body.author_revisions.items()):
            raise Conflict('Someone in that context changed their privacy settings')
        for entry in body.lore:
            topic = entry.topic.strip().casefold()
            db.execute('INSERT INTO fri_server_lore VALUES (?,?,?,?,?,?,?,?) ON CONFLICT(guild_id,topic) DO UPDATE SET '
                       'channel_id=excluded.channel_id,kind=excluded.kind,body=excluded.body,updated=excluded.updated',
                       (uuid.uuid4().hex, guild, body.channel_id, entry.kind, topic, entry.body, now, now))
            lore = db.execute('SELECT id FROM fri_server_lore WHERE guild_id=? AND topic=?', (guild, topic)).fetchone()[0]
            db.execute('DELETE FROM fri_server_lore_sources WHERE lore_id=?', (lore,))
            db.execute('DELETE FROM fri_server_lore_authors WHERE lore_id=?', (lore,))
            db.executemany('INSERT INTO fri_server_lore_sources VALUES (?,?,?)', [(lore, guild, m) for m in set(body.source_ids)])
            db.executemany('INSERT INTO fri_server_lore_authors VALUES (?,?,?,?)',
                           [(lore, guild, user, revision) for user, revision in body.author_revisions.items()])
        for entry in body.self_model:
            db.execute('INSERT INTO fri_self_model VALUES (?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(guild_id,topic) DO UPDATE SET '
                       'kind=excluded.kind,body=excluded.body,source_channel_id=excluded.source_channel_id,'
                       'source_message_id=excluded.source_message_id,author_id=excluded.author_id,'
                       'author_revision=excluded.author_revision,updated=excluded.updated',
                       (uuid.uuid4().hex, guild, entry.kind, entry.topic.strip().casefold(), entry.body, body.channel_id,
                        entry.source_message_id, entry.author_id, body.author_revisions[entry.author_id], now, now))
        for table, most in (('fri_server_lore', 40), ('fri_self_model', 25)):
            db.execute(f'DELETE FROM {table} WHERE guild_id=? AND id NOT IN (SELECT id FROM {table} WHERE guild_id=? '
                       'ORDER BY updated DESC, rowid DESC LIMIT ?)', (guild, guild, most))
    return {'ok': True, 'lore': len(body.lore), 'self_model': len(body.self_model)}


def register(app, store, settings, auth, actor, chat_scope):
    @app.post('/chat/memory/search', dependencies=[auth('fri')])
    def memory_search(body: Search):
        chat_scope(body)
        return search(store, body)

    @app.post('/chat/memory/remember', dependencies=[auth('fri')])
    def memory_remember(body: Remember):
        chat_scope(body)
        return remember_direct(store, body.guild_id, body.conversation_id, body.user_id, body.revision, body.source.model_dump(),
                               body.category, body.note, body.request_text, audience=body.audience,
                               summary_generation=body.summary_generation,
                               summary_dependencies=[row.model_dump() for row in body.summary_dependencies])

    @app.post('/chat/memory/forget', dependencies=[auth('fri')])
    def memory_forget(body: Forget):
        chat_scope(body)
        return forget_direct(store, body.guild_id, body.conversation_id, body.user_id, body.revision, body.source.model_dump(),
                             body.query, body.category)

    @app.post('/agent/memory/reflect', dependencies=[auth('fri')])
    def memory_reflect(body: Reflect):
        actor(body)
        return reflect(store, body)

    @app.post('/agent/memory/{kind}/list', dependencies=[auth('fri')])
    def memory_list(kind: Literal['lore', 'self_model'], body: Actor):
        actor(body, owner=True)
        with store.connection() as db:
            return {'items': [dict(row) for row in db.execute(
                f"SELECT id,kind,topic,body,{'channel_id' if kind == 'lore' else 'source_channel_id'} AS channel_id,updated "
                f'FROM {TABLES[kind]} WHERE guild_id=? ORDER BY updated DESC', (body.guild_id,))]}

    @app.post('/agent/memory/{kind}/clear', dependencies=[auth('fri')])
    def memory_clear(kind: Literal['lore', 'self_model'], body: Owned):
        actor(body, owner=True)
        with store.connection() as db:
            db.execute('BEGIN IMMEDIATE')
            removed = db.execute(f'DELETE FROM {TABLES[kind]} WHERE guild_id=?' + (' AND id=?' if body.id else ''),
                                 (body.guild_id, *([body.id] if body.id else []))).rowcount
            store._audit(db, body.user_id, 'memory_clear', kind, body.id or 'all')
        return {'removed': removed}
