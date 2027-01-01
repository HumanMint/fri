"""Scoped search, server lore, Fri's self-model and the lessons from its look backs, additive to the schema. SWEEP is the triggers' body and the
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

from . import fri_memory_store
from .api import Actor, ChatScope, SummaryDependency
from .fri_agent_store import AgentStore
from .fri_context import ChatSource
from .fri_member_summary import UNSAFE, _current, generation, held, references_current
from .fri_memory import TTL
from .fri_memory_store import SERVER, forget_direct, last_removal, learned, remember_direct
from .privacy import clean, redact
from .store import Conflict, messages_of, summaries_of

FTS = (('fri_turns_fts', 'chat_turns', 'id', 'input, reply'), ('fri_notes_fts', 'personal_notes', 'id', 'category, evidence'),
       ('fri_summaries_fts', 'fri_member_summaries', 'rowid', 'body'))
# Fri's self-model and lessons rest on their sources and authors exactly as lore does. A lesson's authors are its backers.
TABLES = {'lore': 'fri_server_lore', 'self_model': 'fri_self_model', 'lesson': 'fri_lessons'}
CAPS = {'fri_server_lore': 40, 'fri_self_model': 25}  # Rows kept a guild, and so all the context read can hold.
STOP = frozenset('a an and are as at be but by do for from had has have he her him his i in is it me my no not of on or our she so that the their them they this to us was we were what when where which who why will with you your'.split())
EXTRA = {'fri_lessons': ", used REAL NOT NULL, uses INTEGER NOT NULL DEFAULT 0, previous TEXT NOT NULL DEFAULT ''"}
SCHEMA = ''.join(f'''
CREATE TABLE IF NOT EXISTS {t} (id TEXT PRIMARY KEY, guild_id TEXT NOT NULL, channel_id TEXT NOT NULL, kind TEXT NOT NULL,
    topic TEXT NOT NULL, body TEXT NOT NULL, created REAL NOT NULL, updated REAL NOT NULL{EXTRA.get(t, '')}, UNIQUE(guild_id, topic));
CREATE TABLE IF NOT EXISTS {t}_sources (item_id TEXT NOT NULL REFERENCES {t}(id) ON DELETE CASCADE, guild_id TEXT NOT NULL,
    message_id TEXT NOT NULL, PRIMARY KEY(item_id, message_id));
CREATE TABLE IF NOT EXISTS {t}_authors (item_id TEXT NOT NULL REFERENCES {t}(id) ON DELETE CASCADE, guild_id TEXT NOT NULL,
    user_id TEXT NOT NULL, revision INTEGER NOT NULL, PRIMARY KEY(item_id, user_id));
''' for t in TABLES.values()) + '''
CREATE TABLE IF NOT EXISTS fri_memory_places (item_id TEXT NOT NULL, guild_id TEXT NOT NULL, channel_id TEXT NOT NULL, PRIMARY KEY(item_id, channel_id));
CREATE TABLE IF NOT EXISTS fri_lesson_marks (item_id TEXT NOT NULL REFERENCES fri_lessons(id) ON DELETE CASCADE, user_id TEXT NOT NULL,
    revision INTEGER NOT NULL, helped INTEGER NOT NULL DEFAULT 0, hurt INTEGER NOT NULL DEFAULT 0, PRIMARY KEY(item_id, user_id));
''' + 'CREATE INDEX IF NOT EXISTS chat_turn_withdrawals_by_message ON chat_turn_withdrawals(guild_id, message_id);'
# Gone: its channel ({c}) or a parent deleted; a message withdrawn, deleted or fenced; an author opted out, erased since row {t}, or moved on.
WITHDRAWN = ('EXISTS (SELECT 1 FROM chat_channel_withdrawals w WHERE w.guild_id={g} AND (w.channel_id={c} OR w.channel_id IN '
             '(SELECT parent_id FROM chat_thread_parents p WHERE p.guild_id={g} AND p.thread_id={c})))')
# A row of a channel not everyone can read says LOCAL where its channel would be, which no Fri takes for a channel, an older one
# included; fri_memory_places has the real one. A lesson belongs to no channel: its places are all those its sources are from.
LOCAL = 'local'
PLACE = '(SELECT l.channel_id FROM fri_memory_places l WHERE l.item_id=id)'
# {at}: an edit from before it, which a look knew of (see reflect), doesn't count, for a lesson. A deletion always does.
FENCED = '(' + ' OR '.join(f'EXISTS (SELECT 1 FROM {t} x WHERE x.guild_id={{g}} AND x.message_id={{m}}{at})' for t, at in (
    ('chat_turn_withdrawals', ' AND x.at>={at}'), ('chat_turn_deletions', ''), ('chat_message_fences', ''))) + ')'
AUTHOR = ('EXISTS (SELECT 1 FROM personal_preferences f WHERE f.user_id={u} AND f.enabled=0) OR EXISTS (SELECT 1 FROM personal_erasures e '
          'WHERE e.user_id={u} AND e.at>={t}.updated) OR {r} IS NOT coalesce((SELECT revision FROM chat_revisions v WHERE v.user_id={u}), 0)')
GONE = {t: ' OR '.join((
    WITHDRAWN.format(g=f'{t}.guild_id', c=f'{t}.channel_id'),
    f'EXISTS (SELECT 1 FROM fri_memory_places l WHERE l.item_id={t}.id AND ' + WITHDRAWN.format(g='l.guild_id', c='l.channel_id') + ')',
    f'EXISTS (SELECT 1 FROM {t}_sources s WHERE s.item_id={t}.id AND ' + FENCED.format(g='s.guild_id', m='s.message_id', at=f'{t}.updated' if t == TABLES['lesson'] else 0) + ')',
    f'EXISTS (SELECT 1 FROM {t}_authors a WHERE a.item_id={t}.id AND (' + AUTHOR.format(u='a.user_id', r='a.revision', t=t) + '))')) for t in TABLES.values()}
SWEEP = '; '.join(f'DELETE FROM {table} WHERE {gone}' for table, gone in GONE.items()) + (
    '; DELETE FROM fri_lesson_marks WHERE EXISTS (SELECT 1 FROM personal_preferences f WHERE f.user_id=fri_lesson_marks.user_id AND f.enabled=0) '
    'OR revision IS NOT coalesce((SELECT v.revision FROM chat_revisions v WHERE v.user_id=fri_lesson_marks.user_id), 0)')
# An erasure goes straight to its member's rows, whatever its timestamp: a clock stepped back can't keep them.
ERASE = (*(f'DELETE FROM {t} WHERE id IN (SELECT item_id FROM {t}_authors WHERE user_id={{0}})' for t in TABLES.values()),
         'DELETE FROM fri_lesson_marks WHERE user_id={0}')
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
        # Under a name an older Fri never replaces, so lessons and local rows go under it too.
        sql += (f'DROP TRIGGER IF EXISTS fri_lore_sweep_{n}; DROP TRIGGER IF EXISTS fri_memory_sweep_{n}; '
                f'CREATE TRIGGER fri_memory_sweep_{n} {event} ON {table} BEGIN {body}; END;')
    for table in TABLES.values():
        sql += (f'DROP TRIGGER IF EXISTS {table}_places; CREATE TRIGGER {table}_places AFTER DELETE ON {table} '
                'BEGIN DELETE FROM fri_memory_places WHERE item_id=OLD.id; END;')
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


def context_memory(db, guild, conversation='', user=''):
    """What a reply in `conversation` to `user` may draw on. Another channel's local rows never leave here."""
    found = {key: [{**row, 'source_ids': json.loads(row['source_ids']), 'author_revisions': json.loads(row['author_revisions'])}
                   for row in db.execute(f'SELECT kind,topic,body,coalesce({PLACE}, channel_id) AS channel_id,{PLACE} IS NOT NULL AS local,'
                                         f'(SELECT json_group_array(message_id) FROM {t}_sources WHERE item_id=id) AS source_ids,'
                                         f'(SELECT json_group_object(user_id, revision) FROM {t}_authors WHERE item_id=id) AS author_revisions FROM {t} '
                                         f"WHERE guild_id=? AND updated>=? AND NOT ({GONE[t]}) AND ({t}.channel_id<>'{LOCAL}' OR 'public:'||{PLACE}=?) "
                                         f'ORDER BY updated DESC LIMIT {CAPS[t]}', (guild, time.time()-TTL, conversation))]
             for key, t in (('server_lore', TABLES['lore']), ('self_model', TABLES['self_model']))}
    found['lessons'] = lessons(db, guild, user) if user and AgentStore(None, None).config(db)['learning_enabled'] else []
    return {key: rows for key, rows in found.items() if rows}


UNUSED = 30 * 86400
BACKERS = '(SELECT count(*) FROM fri_lessons_authors a WHERE a.item_id=fri_lessons.id)'
BACKS = 'EXISTS (SELECT 1 FROM fri_lessons_authors a WHERE a.item_id=fri_lessons.id AND a.user_id=?)'
HELPED = '(SELECT coalesce(sum(helped), 0) FROM fri_lesson_marks m WHERE m.item_id=fri_lessons.id)'
HURT = '(SELECT coalesce(sum(hurt), 0) FROM fri_lesson_marks m WHERE m.item_id=fri_lessons.id)'
# A member's say is one balance from 2 for (helped) to 2 against (hurt), so never both: a miss first takes back a laugh, and a laugh a
# miss. One member at 2 against ends a lesson with one backer; it takes two for everyone's, however many others laughed.
DROPPED = f'(SELECT count(*) FROM fri_lesson_marks m WHERE m.item_id=fri_lessons.id AND hurt>=2)>=min({BACKERS}, 2)'


def lessons(db, guild, user=None):
    """Every lesson, or those a reply to `user` may use: backed by them or by two members, theirs first."""
    return [{**row, 'source_ids': json.loads(row['source_ids']), 'backed_by': json.loads(row['backed_by'])} for row in db.execute(
        f'SELECT id,body,(SELECT json_group_array(user_id) FROM fri_lessons_authors WHERE item_id=id) AS backed_by,{BACKERS} AS backers,updated,{HELPED} AS helped,{HURT} AS hurt,(SELECT json_group_array(message_id) FROM fri_lessons_sources '
        f'WHERE item_id=id) AS source_ids FROM fri_lessons WHERE guild_id=? AND used>=? AND NOT ({GONE["fri_lessons"]})'
        + (f' AND ({BACKERS}>1 OR {BACKS})' if user else '') + ' ORDER BY backers>1, helped-hurt DESC, updated DESC',
        (guild, time.time()-UNUSED, *([user] if user else ())))]


# The only words, beside STOP, a lesson may share with the chat it came from: about replies, never a thing, a topic or a person.
STYLE = frozenset('''about actual actually after again also answer answers anything asked asking asks back before being better both brief briefly bullet bullets casual chat check choices choose clear clearly concise concrete correct could detail details direct directly does doing done dont
    down each easy else emoji emojis even every example examples explain extra fewer filler first follow formal from full fully funny gentle gets give given gives goes going good have here into ideas instead joke
    jokes joking just keep keeps kind know lead lecture least less lets like line lines link links list lists long longer look made make makes many maybe mean means meant message messages more most much
    must need needs never next nice nothing offer okay once only option options other over paragraph paragraphs part pick plain plainly point question questions quick quickly rambling rather read really repeat reply replies request response right roast same
    sarcasm says sentence sentences serious seriously several short shorter should simple simply skip some something sorry sound specific start steps still stop straight such suggest suggestion suggestions sure take talk talking tease teasing tell than thanks that thats
    their them then there these they thing things think this those tone turn unless until used vague very want wanted wants well were what whats when where which while will with without word words wordy
    works would write wrong your advice help helpful idea ideas improve option options specific suggest suggestion useful
    add all alternative alternatives always another any anyone ask banter best between bit bold bullet can caveat caveats choosing clarify clearer compare con cons context decent detailed did different dry early
    else end ending enough exact exactly explaining explanation explanations few fix format formatting fri full fun get giving got great guess guessing half header headers honest honestly how if instruction instructions
    its let little lot may name named names new normal now off often ok one opinion opinions out own per picking picks pro proper properly pros pun punchline puns put quip quips random real reason reasons
    recommend recommendation recommendations recommended say see set shorten silly simpler solid sometimes source sources spoiler spoilers summarize summary text thorough tip tips too top trim try two usable use usual
    usually various verdict verify wall warning warnings way whole why yes yet'''.split())


def words(text):  # Read twice, as it is and without symbols: "Ⓓⓐⓝ" and "Dan™" are both "dan", as "José" is "jose".
    plain = unicodedata.normalize('NFKD', (said := re.sub("['’]", '', text))+' '+re.sub(r'[^\w\u0300-\u036f]', ' ', said)).casefold().translate(str.maketrans('øłđı', 'oldi'))
    return set(re.findall(r'[^\W\d_]+', ''.join(c for c in plain if not unicodedata.combining(c))))


TWO = re.compile(r'(?i)(?<!one to )\b(?:one or two|two|a few) (?:short|brief) sentences\b')  # Asks for less, but Fri writes about two anyway.
def wording(text, heard, names=(), posts=()):
    """A lesson's text if it can be kept, else None. Blunt on purpose: plain letters only, no quotation marks, no member's name, and no
    word from what the look read but a style word. `heard`: those words. `posts`: the messages themselves, so nothing is quoted and nobody named."""
    text = ' '.join(text.replace('’', "'").split())
    if (not re.fullmatch(r"[A-Za-z][A-Za-z ,.;:'()!?-]{2,159}", text) or re.search(r"\w\.\w|(?<!\w)'|'(?!\w)", text) or clean(text) != text
            or UNSAFE.search(text) or redact(text) != text or OVERRIDE.search(text)):
        return None
    said, loose = words(text), words(re.sub(r'(?i)\ba couple of\b', '', text))  # "Couple" by itself could be about two people.
    if {w for w in loose & set(heard) if len(w) > 1} - STYLE - STOP or said & ({w for name in names for w in words(name) if len(w) > 1} - STOP):
        return None
    run, *chat = [re.findall(r'[^\W_]+', re.sub("['’]", '', t).casefold()) for t in (text, *posts)]
    copied = any(run[n:n+6] == post[k:k+6] for n in range(len(run)-5) for post in chat for k in range(len(post)-5))
    inside = [m[0] for m in re.finditer(r'[A-Z]\w*', text) if text[:m.start()].rstrip(' (-')[-1:] not in ('', '.', '!', '?')]
    if posts and (copied or set(inside) - {'I', 'Fri', 'OK', 'TLDR', 'DM', 'FAQ', 'URL', 'GIF'}):
        return None  # A capital inside a sentence may be anyone's name; six of their words in a row are a quote.
    return TWO.sub('one short sentence', text)


def fenced(db, guild, ids, at=0):
    return bool(ids) and bool(db.execute('SELECT 1 FROM json_each(:ids) m WHERE ' + FENCED.format(g=':g', m='m.value', at=':at'), {'ids': json.dumps(sorted(ids)), 'g': guild, 'at': at}).fetchone())


# The index ranks first, on its own (bm25 is slow beside a join); the filters then pick from its best 200.
RANKED = ('WITH m AS MATERIALIZED (SELECT rowid, bm25({0}) AS rank FROM {0} WHERE {0} MATCH ? ORDER BY rank LIMIT 200) '
          'SELECT x.*, m.rank FROM m JOIN {1} x ON x.{2}=m.rowid WHERE {3} ORDER BY m.rank LIMIT 25')
IN_CHANNEL = 'x.guild_id=? AND NOT ' + WITHDRAWN.format(g='x.guild_id', c='substr(x.channel_id,8)')
TURNS = ('WITH m AS MATERIALIZED (SELECT rowid FROM fri_turns_fts WHERE fri_turns_fts MATCH ?) SELECT x.* FROM m JOIN chat_turns x ON x.id=m.rowid WHERE ' + IN_CHANNEL + " AND x.at>=? AND x.attributed=1 AND x.response_kind='reply' "
         "AND x.channel_id LIKE 'public:%' AND ({}) ORDER BY x.at DESC, x.id DESC")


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
            whole = {r['id']: r for r in db.execute(TURNS.format(own + ' AND x.verbatim=1 AND x.answer_retired=0 AND x.answer_messages_unknown=0'), (match, guild, at, user, conv))}
            inputs = {r['id']: r for r in db.execute(TURNS.format(f"{own} OR (x.audience='server' AND x.channel_id IN ({','.join('?'*len(public))}))") + ' LIMIT 8', (f'input : ({match})', guild, at, user, conv, *public))}
            shown = []
            for row in {**inputs, **whole}.values():
                who, ids = row['user_id'], messages_of(row)
                if (store._privacy_state(db, who) != (row['speaker_revision'], True) or fenced(db, guild, ids) or not store._provenance_current(db, row['provenance'])
                        or min((((int(i) >> 22) + 1420070400000) / 1000 for i in ids if i.isdigit()), default=row['at']) <= last_removal(db, guild, who)):
                    continue
                kept = row['id'] in whole and references_current(db, guild, summaries_of(row))
                if kept or row['id'] in inputs:  # Else it matched on a reply it can't show: that it matched at all would tell.
                    shown.append((row, kept))
            for _, (row, kept) in sorted(zip(bm25([row['input'] + (' ' + row['reply'] if kept else '') for row, kept in shown], match), shown),
                                         key=lambda c: (-c[0], -c[1][0]['id']))[:5]:
                found['turns'].append({
                    'channel_id': row['channel_id'][7:], 'conversation_id': row['channel_id'], 'user_id': row['user_id'], 'at': row['at'], 'author_revision': row['speaker_revision'],
                    'provenance': json.loads(row['provenance']), 'message_ids': messages_of(row), 'input': clean(row['input'], 400),
                    'reply': clean(row['reply'], 400) if kept else '', **({'summaries': summaries_of(row)} if kept else {})})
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
Item = Annotated[str, Field(pattern=r'^[0-9a-f]{32}$')]
LessonStep = create_model('LessonStep', action=(Literal['none', 'add', 'support', 'change', 'drop'], 'none'), id=(str, Field(default='', max_length=40)),
                          text=(str, Field(default='', max_length=400)))
Noticed = create_model('Noticed', category=(str, Field(max_length=20)), note=(str, Field(max_length=400)), said=(str, Field(max_length=4000)), source=(ChatSource, ...))
Reflect = create_model('Reflect', __base__=Actor, channel_id=(Digits, ...), source_ids=(list[Digits], Field(min_length=1, max_length=300)),
                       author_revisions=(dict[Digits, int], Field(min_length=1, max_length=60)), lore=(list[Lore], Field(default=[], max_length=2)),
                       self_model=(list[SelfNote], Field(default=[], max_length=2)),
                       server=(bool, True),  # Everyone can read the channel, and could when each reply went out.
                       # Of a look: how the replies went and who showed it (message: its author, read by Fri), the lessons those reacted to;
                       # told: who said outright how to reply.
                       outcome=(Literal['', 'landed', 'missed', 'ignored', 'unclear'], ''), replies=(int, Field(default=0, ge=0, le=30)),
                       labels=(dict[Literal['category', 'severity', 'topic', 'fix'], str], {}), shown_by=(dict[Digits, Digits], Field(default={}, max_length=3)), told=(dict[Digits, Digits], Field(default={}, max_length=3)),
                       used=(dict[Item, list[Digits]], Field(default={}, max_length=40)), lesson=(LessonStep, LessonStep()),
                       heard=(list[str], Field(default=[], max_length=80)), names=(list[str], Field(default=[], max_length=40)),
                       notes=(list[Noticed], Field(default=[], max_length=2)),
                       edited=(list[Digits], Field(default=[], max_length=300)), read_at=(float, 0))  # Edited by their authors before the look read them, then.
Used = create_model('Used', __base__=Actor, ids=(list[Item], Field(max_length=10)))
Revise = create_model('Revise', __base__=Actor, id=(Item, ...), action=(Literal['drop', 'reword'], ...), text=(str, Field(default='', max_length=400)))
Owned = create_model('Owned', __base__=Actor, id=(str, Field(default='', max_length=40)))


def keep(db, table, body, entries, now):
    """Lore or self-model entries: a topic's row is replaced, its sources and authors with it, but never one kept elsewhere by a local one, or
    the reverse. Local rows have a cap of their own."""
    guild, place, kept = body.guild_id, body.channel_id if not body.server else None, 0
    for e in entries:
        if any(clean(part, 240) != part or part.splitlines() != [part] or UNSAFE.search(part) or redact(part) != part or OVERRIDE.search(part)
               for part in (e.topic, e.body)):
            continue
        topic, item = e.topic.strip().casefold(), uuid.uuid4().hex
        old = db.execute(f'SELECT id,{PLACE} AS place FROM {table} WHERE guild_id=? AND topic=?', (guild, topic)).fetchone()
        if old and old['place'] != place:
            continue
        db.execute(f'DELETE FROM {table} WHERE guild_id=? AND topic=?', (guild, topic))
        db.execute(f'INSERT INTO {table} VALUES (?,?,?,?,?,?,?,?)', (item, guild, LOCAL if place else body.channel_id, e.kind, topic, e.body, now, now))
        rest(db, table, item, guild, place, body.source_ids, body.author_revisions)
        kept += 1
    db.execute(f"DELETE FROM {table} WHERE guild_id=?1 AND (channel_id='{LOCAL}')=?2 AND id NOT IN (SELECT id FROM {table} WHERE guild_id=?1 AND "
               f"(channel_id='{LOCAL}')=?2 ORDER BY updated DESC, rowid DESC LIMIT ?3)", (guild, place is not None, CAPS[table]))
    return kept


def rest(db, table, item, guild, place, sources, authors):
    if place:
        db.execute('INSERT OR IGNORE INTO fri_memory_places VALUES (?,?,?)', (item, guild, place))
    db.executemany(f'INSERT OR IGNORE INTO {table}_sources VALUES (?,?,?)', [(item, guild, m) for m in sorted(set(sources))])
    db.executemany(f'INSERT OR IGNORE INTO {table}_authors VALUES (?,?,?,?)', [(item, guild, u, r) for u, r in authors.items()])


def learn(db, body, now):
    """At most one lesson step, for the members whose messages showed it. A member adds or changes two a day, and nobody
    changes or drops one that others back."""
    guild, step, act = body.guild_id, body.lesson, body.lesson.action
    proof = body.told or (body.shown_by if body.outcome in ('landed', 'missed') else {})  # Never both: who only reacted doesn't back what another said.
    people = {u: body.author_revisions[u] for u in proof.values()}
    if act == 'none' or not people:
        return 'none'
    day, quota = int(now//86400), AgentStore.get(db, 'lesson_day') or {}
    counts = quota.get('counts', {}) if quota.get('day') == day else {}
    text = wording(step.text, {w for t in body.heard for w in words(t)}, body.names, body.heard) if act in ('add', 'change') else ''
    if text is None:
        return 'refused'
    find = f'SELECT id,body FROM fri_lessons WHERE guild_id=? AND {{}}=? AND NOT ({GONE["fri_lessons"]})'
    same = db.execute(find.format('topic'), (guild, text.casefold())).fetchone() if text else None
    row = db.execute(find.format('id'), (guild, step.id)).fetchone()
    if act == 'add' and same:
        act, row = 'support', same
    if act in ('add', 'change'):
        people = {u: r for u, r in people.items() if counts.get(u, 0) < 2}
    backers = {r[0] for r in db.execute('SELECT user_id FROM fri_lessons_authors WHERE item_id=?', (row['id'],))} if row else set()
    if not people or act != 'add' and not row or act == 'change' and same or act in ('change', 'drop') and not backers <= set(people):
        return 'refused'
    item = row['id'] if row and act != 'add' else uuid.uuid4().hex
    if act == 'drop':
        db.execute('DELETE FROM fri_lessons WHERE id=?', (item,))
        return act
    if act == 'add':
        db.execute('INSERT INTO fri_lessons(id,guild_id,channel_id,kind,topic,body,created,updated,used) VALUES (?,?,?,?,?,?,?,?,?)',
                   (item, guild, '', 'lesson', text.casefold(), text, now, now, now))
    elif act == 'change':
        reword(db, row, text, now)
    db.execute('UPDATE fri_lessons SET updated=?,used=? WHERE id=?', (now, now, item))
    rest(db, 'fri_lessons', item, guild, body.channel_id, [m for m, u in proof.items() if u in people], people)
    if act != 'support':
        AgentStore.put(db, 'lesson_day', {'day': day, 'counts': {**counts, **{u: counts.get(u, 0)+1 for u in people}}})
    least = 'DELETE FROM fri_lessons WHERE id IN (SELECT id FROM fri_lessons WHERE guild_id=? AND {} ORDER BY used DESC, rowid DESC LIMIT -1 OFFSET {})'
    db.execute(least.format(BACKERS+'>1', 12), (guild,))
    for user in people:
        db.execute(least.format(f'{BACKERS}=1 AND {BACKS}', 3), (guild, user))
    return act


def reword(db, row, text, now):
    """New words, the old ones kept for an undo. What was said of the old wording doesn't count against the new one."""
    db.execute('UPDATE fri_lessons SET topic=?,body=?,previous=?,updated=? WHERE id=?', (text.casefold(), text, row['body'], now, row['id']))
    db.execute('DELETE FROM fri_lesson_marks WHERE item_id=?', (row['id'],))


def judged(db, body, now):
    """What a look found: the lessons its replies used, helped or hurt; the labels of a miss; the lesson step."""
    from .fri_reply_checks import LABELS
    people, landed = sorted(set(body.shown_by.values())), body.outcome == 'landed'
    if body.outcome in ('landed', 'missed'):
        for item, users in body.used.items():
            if db.execute('SELECT 1 FROM fri_lessons WHERE id=? AND guild_id=?', (item, body.guild_id)).fetchone():
                db.executemany('INSERT INTO fri_lesson_marks VALUES (?,?,?,?,?) ON CONFLICT(item_id,user_id) DO UPDATE SET '
                               'helped=max(0, min(2, helped-hurt+excluded.helped-excluded.hurt)),hurt=max(0, min(2, hurt-helped+excluded.hurt-excluded.helped))', [(item, u, body.author_revisions[u], landed, not landed) for u in set(users)])
        db.execute(f'DELETE FROM fri_lessons WHERE guild_id=? AND {DROPPED}', (body.guild_id,))
    missed = body.outcome == 'missed' and people and all(body.labels.get(key) in allowed for key, allowed in LABELS.items())
    if missed:
        db.execute('INSERT INTO fri_reply_findings(at,turn_at,user_id,revision,provenance,space,category,severity,topic,fix) VALUES (?,?,?,?,?,?,?,?,?,?)',
                   (now, now, people[0], body.author_revisions[people[0]], json.dumps([{'user_id': u, 'revision': body.author_revisions[u]} for u in people[1:]]),
                    'public', *(body.labels[key] for key in LABELS)))
    db.execute('INSERT INTO fri_reply_check_runs VALUES (?,?,?,?,?,?,?)', (uuid.uuid4().hex, now, body.replies, int(bool(missed)), 'completed', 'look back', ''))
    return learn(db, body, now)


def due(db, guild, now):
    """The day's self-check, once three new misses came in: the lessons and the labels it reads, never chat text."""
    from .fri_reply_checks import summarize
    last = AgentStore.get(db, 'lesson_check', 0)
    if now-last < 86400 or db.execute('SELECT count(*) FROM fri_reply_findings WHERE at>?', (last,)).fetchone()[0] < 3:
        return None
    AgentStore.put(db, 'lesson_check', now)
    return {'lessons': [{k: v for k, v in row.items() if k not in ('source_ids', 'backed_by', 'updated')} for row in lessons(db, guild)], 'misses': summarize(db, 30)['themes'][:10]}


def reflect(store, settings, body):
    guild, now = body.guild_id, time.time()
    with store.connection() as db:
        db.execute('BEGIN IMMEDIATE')
        if not (config := AgentStore(store, settings).config(db))['enabled'] or not config['learning_enabled']:
            raise Conflict('Learning is off')
        if db.execute('SELECT ' + WITHDRAWN.format(g=':g', c=':c'), {'g': guild, 'c': body.channel_id}).fetchone()[0]:
            raise Conflict('That channel was deleted')
        if fenced(db, guild, set(body.source_ids)-set(body.edited)) or fenced(db, guild, body.edited, body.read_at):
            raise Conflict('A message it rests on was edited or deleted')
        if any(store._privacy_state(db, user) != (revision, True) for user, revision in body.author_revisions.items()):
            raise Conflict('Someone in that context changed their privacy settings')
        done = {'ok': True, **{key: keep(db, TABLES[key], body, [] if body.edited else getattr(body, key), now) for key in ('lore', 'self_model')}}  # Only a lesson may rest on an edited message.
        if body.outcome:
            done['lesson'] = judged(db, body, now)
            done['notes'] = [fri_memory_store.keep_noticed(db, guild, 'public:'+body.channel_id, n.source.user_id, n.category, n.note, n.said, n.source.model_dump(),
                                          audience='server' if body.server else 'conversation') for n in body.notes if n.source.id not in body.edited]
            done['check'] = due(db, guild, now)
    return done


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
    def memory_list(kind: Literal['lore', 'self_model', 'lesson'], body: Actor):
        actor(body, owner=True)
        with store.connection() as db:
            if kind == 'lesson':
                return {'items': lessons(db, body.guild_id)}
            return {'items': [dict(row) for row in db.execute(
                f'SELECT id,kind,topic,body,channel_id,updated FROM {TABLES[kind]} '
                f'WHERE guild_id=? AND updated>=? AND NOT ({GONE[TABLES[kind]]}) ORDER BY updated DESC', (body.guild_id, time.time()-TTL))]}

    @app.post('/agent/memory/{kind}/clear', dependencies=[auth('fri')])
    def memory_clear(kind: Literal['lore', 'self_model', 'lesson'], body: Owned):
        actor(body, owner=True)
        with store.connection() as db:
            db.execute('BEGIN IMMEDIATE')
            removed = db.execute(f'DELETE FROM {TABLES[kind]} WHERE guild_id=?' + (' AND id=?' if body.id else ''), (body.guild_id, *([body.id] if body.id else []))).rowcount
            store._audit(db, body.user_id, 'memory_clear', kind, body.id or 'all')
        return {'removed': removed}

    @app.post('/agent/memory/lesson/used', dependencies=[auth('fri')])
    def lesson_used(body: Used):
        with store.connection() as db:
            db.executemany('UPDATE fri_lessons SET uses=uses+1,used=? WHERE id=? AND guild_id=?', [(time.time(), i, body.guild_id) for i in body.ids])
        return {'ok': True}

    @app.post('/agent/memory/lesson/{by}', dependencies=[auth('fri')])
    def lesson_revise(by: Literal['revise', 'undo'], body: Revise):
        """The self-check's one step, in words the lesson already had or style words; or the owner's way back to the wording before."""
        actor(body, owner=True)
        with store.connection() as db:
            db.execute('BEGIN IMMEDIATE')
            row = db.execute('SELECT id,body,previous FROM fri_lessons WHERE id=? AND guild_id=?', (body.id, body.guild_id)).fetchone()
            text = row and (row['previous'] if by == 'undo' else wording(body.text, words(body.text)-words(row['body']), (), ['']))
            if row and by == 'revise' and body.action == 'drop':
                db.execute('DELETE FROM fri_lessons WHERE id=?', (row['id'],))
            elif text and not db.execute('SELECT 1 FROM fri_lessons WHERE guild_id=? AND topic=?', (body.guild_id, text.casefold())).fetchone():
                reword(db, row, text, time.time())
            else:
                return {'changed': 0}
            store._audit(db, body.user_id, 'lesson_'+by, body.action, body.id)
        return {'changed': 1}
