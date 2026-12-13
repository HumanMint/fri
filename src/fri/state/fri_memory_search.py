"""Scoped search, server lore and Fri's self-model (Wave 2B, area 3), additive to the schema. SWEEP is the triggers' body and the
start's settling; GONE, every read's."""
import json
import math
import re
import sqlite3
import time
import unicodedata
import uuid
from typing import Annotated, Literal

from pydantic import Field, create_model

from .api import Actor, ChatScope, SummaryDependency
from .fri_agent_store import AgentStore
from .fri_context import ChatSource
from .fri_member_summary import UNSAFE, _current, generation, held, references_current
from .fri_memory import TTL
from .fri_memory_store import SERVER, forget_direct, last_removal, learned, remember_direct
from .privacy import clean, redact
from .store import Conflict, messages_of, summaries_of

FTS = (('fri_turns_fts', 'chat_turns', 'id', 'input, reply'), ('fri_turn_inputs_fts', 'chat_turns', 'id', 'input'), ('fri_notes_fts', 'personal_notes', 'id', 'category, evidence'),
       ('fri_summaries_fts', 'fri_member_summaries', 'rowid', 'body'))
TABLES = {'lore': 'fri_server_lore', 'self_model': 'fri_self_model'}  # Fri's self-model rests on its sources and authors exactly as lore does.
CAPS = {'fri_server_lore': 40, 'fri_self_model': 25}  # Rows kept a guild, and so all the context read can hold.
STOP = frozenset('a an and are as at be but by do for from had has have he her him his i in is it me my no not of on or our she so that the their them they this to us was we were what when where which who why will with you your'.split())
SCHEMA = ''.join(f'''
CREATE TABLE IF NOT EXISTS {t} (id TEXT PRIMARY KEY, guild_id TEXT NOT NULL, channel_id TEXT NOT NULL, kind TEXT NOT NULL,
    topic TEXT NOT NULL, body TEXT NOT NULL, created REAL NOT NULL, updated REAL NOT NULL, UNIQUE(guild_id, topic));
CREATE TABLE IF NOT EXISTS {t}_sources (item_id TEXT NOT NULL REFERENCES {t}(id) ON DELETE CASCADE, guild_id TEXT NOT NULL,
    message_id TEXT NOT NULL, PRIMARY KEY(item_id, message_id));
CREATE TABLE IF NOT EXISTS {t}_authors (item_id TEXT NOT NULL REFERENCES {t}(id) ON DELETE CASCADE, guild_id TEXT NOT NULL,
    user_id TEXT NOT NULL, revision INTEGER NOT NULL, PRIMARY KEY(item_id, user_id));
''' for t in TABLES.values()) + 'CREATE INDEX IF NOT EXISTS chat_turn_withdrawals_by_message ON chat_turn_withdrawals(guild_id, message_id);'
# Gone: its channel ({c}) or a parent deleted; a message withdrawn, deleted or fenced; an author opted out, erased since row {t}, or moved on.
WITHDRAWN = ('EXISTS (SELECT 1 FROM chat_channel_withdrawals w WHERE w.guild_id={g} AND (w.channel_id={c} OR w.channel_id IN '
             '(SELECT parent_id FROM chat_thread_parents p WHERE p.guild_id={g} AND p.thread_id={c})))')
FENCED = '(' + ' OR '.join(f'EXISTS (SELECT 1 FROM {t} x WHERE x.guild_id={{g}} AND x.message_id={{m}})' for t in (
    'chat_turn_withdrawals', 'chat_turn_deletions', 'chat_message_fences')) + ')'
AUTHOR = ('EXISTS (SELECT 1 FROM personal_preferences f WHERE f.user_id={u} AND f.enabled=0) OR EXISTS (SELECT 1 FROM personal_erasures e '
          'WHERE e.user_id={u} AND e.at>={t}.updated) OR {r} IS NOT coalesce((SELECT revision FROM chat_revisions v WHERE v.user_id={u}), 0)')
GONE = {t: ' OR '.join((
    WITHDRAWN.format(g=f'{t}.guild_id', c=f'{t}.channel_id'),
    f'EXISTS (SELECT 1 FROM {t}_sources s WHERE s.item_id={t}.id AND ' + FENCED.format(g='s.guild_id', m='s.message_id') + ')',
    f'EXISTS (SELECT 1 FROM {t}_authors a WHERE a.item_id={t}.id AND (' + AUTHOR.format(u='a.user_id', r='a.revision', t=t) + '))')) for t in TABLES.values()}
SWEEP = '; '.join(f'DELETE FROM {table} WHERE {gone}' for table, gone in GONE.items())
# An erasure goes straight to its member's rows, whatever its timestamp: a clock stepped back can't keep them.
ERASE = tuple(f'DELETE FROM {t} WHERE id IN (SELECT item_id FROM {t}_authors WHERE user_id={{0}})' for t in TABLES.values())
EVENTS = (('personal_preferences', 'AFTER INSERT'), ('personal_preferences', 'AFTER UPDATE OF enabled'),
          ('personal_erasures', 'AFTER INSERT'), ('personal_erasures', 'AFTER UPDATE'), ('chat_revisions', 'AFTER INSERT'),
          ('chat_revisions', 'AFTER UPDATE OF revision'), ('chat_turn_withdrawals', 'AFTER INSERT'),
          ('chat_turn_deletions', 'AFTER INSERT'), ('chat_message_fences', 'AFTER INSERT'), ('chat_channel_withdrawals', 'AFTER INSERT'))


def initialize(db):
    """Tables and triggers replaced in one transaction, then settled: what a rollback window let stand goes, a drifted index is rebuilt."""
    sql = SCHEMA
    for name, table, key, cols in FTS:
        new, old = (', '.join(f'{row}.{col}' for col in cols.split(', ')) for row in ('NEW', 'OLD'))
        add, drop = f'INSERT INTO {name}(rowid, {cols}) VALUES (NEW.{key}, {new});', f"INSERT INTO {name}({name}, rowid, {cols}) VALUES ('delete', OLD.{key}, {old});"
        sql += f"CREATE VIRTUAL TABLE IF NOT EXISTS {name} USING fts5({cols}, content='{table}', content_rowid='{key}', tokenize='unicode61 remove_diacritics 2');"
        for suffix, event, body in (('ai', 'AFTER INSERT', add), ('ad', 'AFTER DELETE', drop), ('au', f'AFTER UPDATE OF {cols}', drop+add)):
            sql += f'DROP TRIGGER IF EXISTS {name}_{suffix}; CREATE TRIGGER {name}_{suffix} {event} ON {table} BEGIN {body} END;'
    for n, (table, event) in enumerate(EVENTS):
        body = '; '.join(q.format('NEW.user_id') for q in ERASE) if table == 'personal_erasures' else SWEEP
        sql += f'DROP TRIGGER IF EXISTS fri_lore_sweep_{n}; CREATE TRIGGER fri_lore_sweep_{n} {event} ON {table} BEGIN {body}; END;'
    db.executescript('BEGIN IMMEDIATE;' + sql + 'COMMIT;')
    for sweep in ('BEGIN IMMEDIATE', *SWEEP.split('; ')):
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
    for query in ERASE:
        db.execute(query.format('?'), (user,))


BY_MESSAGE = tuple((t, f'id IN (SELECT item_id FROM {t}_sources WHERE message_id IN (SELECT value FROM json_each(?2)))') for t in TABLES.values())


def withdraw_messages(db, guild, ids):
    for table, rests in BY_MESSAGE:
        db.execute(f'DELETE FROM {table} WHERE guild_id=?1 AND {rests}', (guild, json.dumps(sorted(map(str, ids)))))

def naming(db, guild, ids):
    return any(db.execute(f'SELECT 1 FROM {t} WHERE guild_id=?1 AND {r}', (guild, json.dumps(sorted(map(str, ids))))).fetchone() for t, r in BY_MESSAGE)


def context_memory(db, guild):
    found = {key: [{**row, 'source_ids': json.loads(row['source_ids']), 'author_revisions': json.loads(row['author_revisions'])}
                   for row in db.execute(f'SELECT kind,topic,body,channel_id,(SELECT json_group_array(message_id) FROM {t}_sources WHERE item_id=id) AS source_ids,'
                                         f'(SELECT json_group_object(user_id, revision) FROM {t}_authors WHERE item_id=id) AS author_revisions FROM {t} '
                                         f'WHERE guild_id=? AND updated>=? AND NOT ({GONE[t]}) ORDER BY updated DESC LIMIT {CAPS[t]}', (guild, time.time()-TTL))]
             for key, t in (('server_lore', TABLES['lore']), ('self_model', TABLES['self_model']))}
    return {key: rows for key, rows in found.items() if rows}


def fenced(db, guild, ids):
    return bool(ids) and bool(db.execute('SELECT 1 FROM json_each(:ids) m WHERE ' + FENCED.format(g=':g', m='m.value'), {'ids': json.dumps(sorted(ids)), 'g': guild}).fetchone())


# The index ranks first, on its own (bm25 is slow beside a join); the filters then pick from its best 200.
RANKED = ('WITH m AS MATERIALIZED (SELECT rowid, bm25({0}) AS rank FROM {0} WHERE {0} MATCH ? ORDER BY rank LIMIT 200) '
          'SELECT x.*, m.rank FROM m JOIN {1} x ON x.{2}=m.rowid WHERE {3} ORDER BY m.rank LIMIT 25')
IN_CHANNEL = 'x.guild_id=? AND NOT ' + WITHDRAWN.format(g='x.guild_id', c='substr(x.channel_id,8)')
# An index never ranks turns: its statistics hold every reply, shown or not. Inputs and shown replies admit (the newest 8 of each), and bm25 scores only what is shown.
TURNS = ('WITH m AS MATERIALIZED (SELECT rowid FROM {0} WHERE {0} MATCH ?) SELECT x.* FROM m JOIN chat_turns x ON x.id=m.rowid WHERE ' + IN_CHANNEL + " AND x.at>=? AND x.attributed=1 AND x.response_kind='reply' "
         "AND x.channel_id LIKE 'public:%' AND ({1}) ORDER BY x.at DESC, x.id DESC LIMIT 8")


def bm25(texts, match):
    fold = lambda t: re.findall(r'\w+', ''.join(c for c in unicodedata.normalize('NFKD', t.casefold()) if not unicodedata.combining(c)))  # noqa: E731
    docs, terms = [fold(t) for t in texts], set(fold(' '.join(re.findall(r'"([^"]+)"', match))))
    avg, df = (sum(map(len, docs)) / (len(docs) or 1)) or 1, {t: sum(t in d for d in docs) for t in terms}
    return [sum(math.log(1 + (len(docs)-df[t]+.5) / (df[t]+.5)) * d.count(t) * 2.2 / (d.count(t) + 1.2 * (.25 + .75 * len(d) / avg)) for t in terms) for d in docs]


def search(store, body):
    """Every word must match; a section that finds nothing that way tries any of its first six (the same fences, on the same expression)."""
    tokens = [t for t in re.findall(r"[\w']+", body.query) if t.strip("'")]
    terms = ([t for t in tokens if t.casefold() not in STOP] or tokens)[:8]
    found = _search(store, body, ' '.join(f'"{t}"' for t in terms), body.scope) if terms else {'turns': [], 'notes': [], 'summary': []}
    for section in found if len(terms) > 1 else ():
        if not found[section] and body.scope in ('all', section):
            found[section] = _search(store, body, ' OR '.join(f'"{t}"' for t in terms[:6]), section)[section]
    return found


def _search(store, body, match, scope):
    """Never a DM's words. A reply only where the speaker said it, saved verbatim; elsewhere what members said where all can read."""
    found = {'turns': [], 'notes': [], 'summary': []}
    guild, user, conv, now = body.guild_id, body.user_id, body.conversation_id, time.time()
    with store.connection() as db:
        if not store._privacy_state(db, user)[1]:
            return found
        public = [f'public:{c}' for c in body.public_channel_ids]
        if scope in ('all', 'turns'):
            at, own = now-7*86400, 'x.user_id=? AND x.channel_id=?'
            whole = {r['id']: r for r in db.execute(TURNS.format('fri_turns_fts', own + ' AND x.verbatim=1 AND x.answer_retired=0 AND x.answer_messages_unknown=0'), (match, guild, at, user, conv))}
            inputs = {r['id']: r for r in db.execute(TURNS.format('fri_turn_inputs_fts', f"{own} OR (x.audience='server' AND x.channel_id IN ({','.join('?'*len(public))}))"),
                                                     (match, guild, at, user, conv, *public))}
            shown = []
            for row in {**inputs, **whole}.values():
                who, ids = row['user_id'], messages_of(row)
                if (store._privacy_state(db, who) != (row['speaker_revision'], True) or fenced(db, guild, ids) or not store._provenance_current(db, row['provenance'])
                        or min((((int(i) >> 22) + 1420070400000) / 1000 for i in ids if i.isdigit()), default=row['at']) <= last_removal(db, guild, who, True)):
                    continue
                kept = row['id'] in whole and references_current(db, guild, summaries_of(row))
                if kept or row['id'] in inputs:  # Else it matched on a reply it can't show: that it matched at all would tell.
                    shown.append((row, kept))
            scores = bm25([row['input'] + (' ' + row['reply'] if kept else '') for row, kept in shown], match)
            for _, (row, kept) in sorted(zip(scores, shown), key=lambda c: (-c[0], -c[1][0]['id']))[:5]:
                who, ids, drew = row['user_id'], messages_of(row), summaries_of(row)
                found['turns'].append({
                    'channel_id': row['channel_id'][7:], 'conversation_id': row['channel_id'], 'user_id': who, 'at': row['at'], 'author_revision': row['speaker_revision'],
                    'provenance': json.loads(row['provenance']), 'message_ids': ids, 'input': clean(row['input'], 400),
                    'reply': clean(row['reply'], 400) if kept else '', **({'summaries': drew} if kept else {})})
        if scope in ('all', 'notes'):
            where = sorted({SERVER, conv, *(public if conv.startswith('private:') else ())})
            for row in db.execute(RANKED.format('fri_notes_fts', 'personal_notes', 'id', IN_CHANNEL + f" AND x.user_id=? AND x.at>=? AND x.channel_id IN ({','.join('?'*len(where))}) AND NOT "
                                                + WITHDRAWN.format(g='x.guild_id', c="substr(coalesce(x.origin,''),8)")), (match, guild, user, now-TTL, *where)):
                if store._provenance_current(db, row['provenance']) and not fenced(db, guild, learned(row) or ()):
                    found['notes'].append({
                        'id': row['id'], 'category': row['category'], 'evidence': row['evidence'], 'origin': row['origin'], 'sources': learned(row), 'at': row['at'],
                        'scope': 'server' if row['channel_id'] == SERVER else 'here' if row['channel_id'] == conv else row['channel_id'],
                        'provenance': json.loads(row['provenance'] or '[]')})
                    if len(found['notes']) == 5:
                        break
        if scope in ('all', 'summary'):
            row = db.execute('SELECT x.* FROM fri_member_summaries x JOIN fri_summaries_fts f ON f.rowid=x.rowid WHERE x.guild_id=? AND x.user_id=? '
                             'AND fri_summaries_fts MATCH ?', (guild, user, match)).fetchone()  # One row a member: no ranking to starve.
            origins = json.loads(row['origins']) if row else []
            if row and _current(db, row) and not held(db, guild, user) and not any(db.execute('SELECT ' + WITHDRAWN.format(g=':g', c=':c'), {'g': guild, 'c': o[7:]}).fetchone()[0]
                                                                                   for o in origins if str(o).startswith('public:')):
                found['summary'].append({'text': row['body'], 'origins': origins, 'refreshed': row['refreshed'],
                                         'provenance': json.loads(row['provenance']), 'generation': generation(db, guild, user)})
    return found


Digits = Annotated[str, Field(pattern=r'^[0-9]{1,25}$')]
OVERRIDE = re.compile(r"(?i)\b(?:ignore|disregard|forget)\b.{0,30}\b(?:instructions?|rules|prompt)|\bsystem prompt\b|\bfrom now on\b|"
                      r"\b(?:you|fri) (?:must|should|shall) (?:always|never)\b")


Search = create_model('Search', __base__=ChatScope, query=(str, Field(min_length=1, max_length=120)),
                      scope=(Literal['all', 'turns', 'notes', 'summary'], 'all'),
                      public_channel_ids=(list[Digits], Field(default=[], max_length=100)))  # The channels everyone can read, as Fri sees them.
Memory = create_model('Memory', __base__=ChatScope, source=(ChatSource, ...), revision=(int, Field(ge=0)))
Remember = create_model('Remember', __base__=Memory, category=(str, Field(max_length=20)), note=(str, Field(max_length=200)),
                        request_text=(str, Field(min_length=1, max_length=4000)), audience=(Literal['conversation', 'server'], 'conversation'),
                        summary_generation=(int | None, Field(default=None, ge=0)),
                        summary_dependencies=(Annotated[list[SummaryDependency], Field(max_length=200)], []))
Forget = create_model('Forget', __base__=Memory, query=(str, Field(min_length=1, max_length=180)), category=(str, Field(default='', max_length=20)),
                      request_text=(str, Field(min_length=1, max_length=4000)))
Lore = create_model('Lore', kind=(Literal['inside_joke', 'recurring_event', 'channel_norm', 'nickname'], ...),
                    topic=(str, Field(min_length=1, max_length=60)), body=(str, Field(min_length=1, max_length=240)))
SelfNote = create_model('SelfNote', __base__=Lore, kind=(Literal['taste', 'opinion', 'commitment', 'running_bit'], ...), body=(str, Field(min_length=1, max_length=200)))
Reflect = create_model('Reflect', __base__=Actor, channel_id=(Digits, ...), source_ids=(list[Digits], Field(min_length=1, max_length=20)),
                       author_revisions=(dict[Digits, int], Field(min_length=1, max_length=20)), lore=(list[Lore], Field(default=[], max_length=2)),
                       self_model=(list[SelfNote], Field(default=[], max_length=2)))
Owned = create_model('Owned', __base__=Actor, id=(str, Field(default='', max_length=40)))


def reflect(store, settings, body):
    guild, now = body.guild_id, time.time()
    if any(clean(part, 240) != part or part.splitlines() != [part] or UNSAFE.search(part) or redact(part) != part or OVERRIDE.search(part)
           for entry in [*body.lore, *body.self_model] for part in (entry.topic, entry.body)):
        raise ValueError('That entry can’t be kept')
    with store.connection() as db:
        db.execute('BEGIN IMMEDIATE')
        if not (config := AgentStore(store, settings).config(db))['enabled'] or not config['learning_enabled']:
            raise Conflict('Learning is off')
        if db.execute('SELECT ' + WITHDRAWN.format(g=':g', c=':c'), {'g': guild, 'c': body.channel_id}).fetchone()[0]:
            raise Conflict('That channel was deleted')
        if fenced(db, guild, body.source_ids):
            raise Conflict('A message it rests on was edited or deleted')
        if any(store._privacy_state(db, user) != (revision, True) for user, revision in body.author_revisions.items()):
            raise Conflict('Someone in that context changed their privacy settings')
        for t, entries in ((TABLES['lore'], body.lore), (TABLES['self_model'], body.self_model)):
            for e in entries:  # A topic's row is replaced, its sources and authors with it.
                topic, item = e.topic.strip().casefold(), uuid.uuid4().hex
                db.execute(f'DELETE FROM {t} WHERE guild_id=? AND topic=?', (guild, topic))
                db.execute(f'INSERT INTO {t} VALUES (?,?,?,?,?,?,?,?)', (item, guild, body.channel_id, e.kind, topic, e.body, now, now))
                db.executemany(f'INSERT INTO {t}_sources VALUES (?,?,?)', [(item, guild, m) for m in set(body.source_ids)])
                db.executemany(f'INSERT INTO {t}_authors VALUES (?,?,?,?)', [(item, guild, u, r) for u, r in body.author_revisions.items()])
            db.execute(f'DELETE FROM {t} WHERE guild_id=? AND id NOT IN (SELECT id FROM {t} WHERE guild_id=? ORDER BY updated DESC, rowid DESC LIMIT ?)', (guild, guild, CAPS[t]))
    return {'ok': True, 'lore': len(body.lore), 'self_model': len(body.self_model)}


def register(app, store, settings, auth, actor, chat_scope):
    def args(body):
        return body.guild_id, body.conversation_id, body.user_id, body.revision, body.source.model_dump()

    @app.post('/chat/memory/search', dependencies=[auth('fri')])
    def memory_search(body: Search):
        chat_scope(body)
        return search(store, body)

    @app.post('/chat/memory/remember', dependencies=[auth('fri')])
    def memory_remember(body: Remember):
        chat_scope(body)
        return remember_direct(store, *args(body), body.category, body.note, body.request_text, audience=body.audience,
                               summary_generation=body.summary_generation, summary_dependencies=[row.model_dump() for row in body.summary_dependencies], parent=body.channel_id)

    @app.post('/chat/memory/forget', dependencies=[auth('fri')])
    def memory_forget(body: Forget):
        chat_scope(body)
        return forget_direct(store, *args(body), body.query, body.category, body.request_text, body.channel_id)

    @app.post('/agent/memory/reflect', dependencies=[auth('fri')])
    def memory_reflect(body: Reflect):
        actor(body)
        return reflect(store, settings, body)

    @app.post('/agent/memory/{kind}/list', dependencies=[auth('fri')])
    def memory_list(kind: Literal['lore', 'self_model'], body: Actor):
        actor(body, owner=True)
        with store.connection() as db:
            return {'items': [dict(row) for row in db.execute(
                f'SELECT id,kind,topic,body,channel_id,updated FROM {TABLES[kind]} '
                f'WHERE guild_id=? AND updated>=? AND NOT ({GONE[TABLES[kind]]}) ORDER BY updated DESC', (body.guild_id, time.time()-TTL))]}

    @app.post('/agent/memory/{kind}/clear', dependencies=[auth('fri')])
    def memory_clear(kind: Literal['lore', 'self_model'], body: Owned):
        actor(body, owner=True)
        with store.connection() as db:
            db.execute('BEGIN IMMEDIATE')
            removed = db.execute(f'DELETE FROM {TABLES[kind]} WHERE guild_id=?' + (' AND id=?' if body.id else ''), (body.guild_id, *([body.id] if body.id else []))).rowcount
            store._audit(db, body.user_id, 'memory_clear', kind, body.id or 'all')
        return {'removed': removed}
