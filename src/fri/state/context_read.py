"""`/chat/context` as a pure read (A-3b, D-024, D-028): no write, whatever the state of the database.

The handler used to write as it read: retention deletes, a note or turn whose provenance revision moved deleted, a
lapsed member summary dropped (retiring the replies and work that drew on it), a pending question's TTL delete, the
loops' prune, the monthly spend-guard audit row. Each is now a filter that leaves out, or presents as retired, exactly
what the write would have removed or changed, so the bytes are the ones the route answered. The writes themselves are
`read_passes` (see there), run through the kernel's `store_maintenance` entry point.

Every part is read in two halves, `<part>_ids` then `<part>_rows`. The first picks candidates by window (newest N, within
a time, a LIMIT). The second emits the rows for those ids and applies every eligibility predicate the read applies:
provenance current, memory enabled, retirement and holds, origin rules. The recheck (A-3b PR 2) calls the second half with
the ids it kept, so the two can't drift. Expiry that is a promise to a member (a summary's 30 days, a reminder's lease,
a pending question's TTL) is a predicate of the second half, not of the window. The windows and the promises are listed
per part in the pull request.

The read also returns, beside the response and never in it, the ids of every row each part used (`Read.used`): only a
row that passed eligibility and was emitted.

Each part reads the clock once, where it begins (`clock()`), and both its halves judge at that instant, so a promise that
expires while the read runs is judged where the part reads it, never between its halves. The old handler also applied its
transitions in an order, and `ORDER` is it: the read presents the state as if each had run before the parts after it, and
`read_passes` runs them in that order. A transition that has more than one order on trunk (a reminder's cancellation,
`reminder_state`) is one function, which the read projects and the pass writes.
"""

from __future__ import annotations

import calendar
import json
import time
from dataclasses import dataclass, field

from .fri_context import ChatSource
from .fri_member_summary import (
    HOLDING,
    RETIRED,
    WORK_TITLE,
    WRITES,
    _current,
    generation,
    held,
    summary_row,
    view,
    writes,
)
from .fri_memory_store import HORIZON, SERVER, learned, limit
from .fri_pending import standing as pending_standing
from .fri_social_store import ACTIVE, Social
from .store import (
    CLAUDE_SOFT_LIMIT,
    ELSEWHERE_SECONDS,
    ELSEWHERE_TURNS,
    LOOP_ITEMS,
    LOOP_SETTLED_SECONDS,
    LOOP_UNDERWAY_SECONDS,
    Store,
    messages_of,
    summaries_of,
)

# What the old handler did as it read, in the order it did it. `read_passes.STEPS` has one function for each, and runs
# them in this order; the read's parts follow it too: a summary that lapsed (with the work and reminders that drew on it)
# before the loops' prune, before a turn's retirement, before the exchanges whose revision moved.
ORDER = ('retention', 'notes', 'summaries', 'exchanges', 'pending', 'loops', 'spend')

RETENTION = 7 * 86400  # What `chat_turns` keeps (the old read's `DELETE ... at<now-7d`): a promise.
RESEARCH = 86400  # Web research: kept 24 hours.
TURNS = 6  # A selection window: how many saved exchanges Fri's model reads back.
FACTS = 20
RESEARCH_ITEMS = 3
REQUESTS = 5
PENDING_REMINDER = 900  # A reminder or plan nobody confirmed within this long expires.


def clock():
    return time.time()


@dataclass
class Read:
    response: dict
    used: dict = field(default_factory=dict)


# --- the connection ------------------------------------------------------------------------------------------------

class Lapses:
    """Which member summaries have lapsed (expired or built under a privacy state since changed) and so are gone, as
    far as this read goes: the row is still there until `read_passes` drops it. It's also an SQL function,
    `fri_lapsed(guild, user)`, so a predicate can say so."""

    def __init__(self, db):
        self.db, self.seen = db, {}
        db.create_function('fri_lapsed', 2, lambda guild, user: int(self(guild, user)), deterministic=True)

    def __call__(self, guild, user):
        key = (guild, user)
        if key not in self.seen:
            row = summary_row(self.db, guild, user)
            self.seen[key] = bool(row) and not _current(self.db, row)  # fri_member_summary.kept, without its drop
        return self.seen[key]

    def held(self, guild, user):
        """fri_member_summary.held: a lapsed summary is gone, not held."""
        return not self(guild, user) and held(self.db, guild, user)


def current_provenance(db, provenance):
    """Every member whose words a row drew on still has the privacy state it was saved under, memory on."""
    return all(Store._privacy_state(db, s['user_id']) == (s['revision'], True) for s in provenance)


def placeholders(ids):
    return ','.join('?' * len(ids))


# --- turns ----------------------------------------------------------------------------------------------------------

TURN_COLUMNS = ('id,input,reply,verbatim,answer_messages_unknown,source,at,response_kind,reaction,allow_closing,burst,'
                'provenance,attributed,user_id,summary_generation,summary_dependencies,'
                'CASE WHEN answer_retired=0 THEN coalesce(reply_message_id,answer_key) END AS answer_id')


def saved_turn_ids(db, now, guild, channel, user):
    """The member's newest saved exchanges here that still stand. The old read cut at six first and deleted the ones
    whose provenance had moved, so the next read took six again; this takes the six that stand."""
    ids = []
    for row in db.execute('SELECT id,provenance FROM chat_turns WHERE guild_id=? AND channel_id=? AND user_id=? AND at>=? '
                          'ORDER BY id DESC', (guild, channel, user, now - RETENTION)):
        if current_provenance(db, json.loads(row['provenance'] or '[]')):
            ids.append(row['id'])
            if len(ids) == TURNS:
                break
    return ids[::-1]


def retires(turn, lapses, guild):
    """Whether a reply drew on a summary that lapsed (fri_member_summary.retire and retire_dependents)."""
    return bool((turn['summary_generation'] is not None and lapses(guild, turn['user_id'])) or
                any(lapses(guild, item['user_id']) for item in json.loads(turn['summary_dependencies'] or '[]')))


def retire_turn(turn, lapses, guild):
    """A reply that drew on a summary that lapsed keeps a breadcrumb, not its words."""
    if retires(turn, lapses, guild):
        turn.update(reply=RETIRED, verbatim=0, summary_generation=None, summary_dependencies=None)


def turn_rows(db, now, lapses, guild, channel, user, ids, dependencies, emitted=None):
    """emitted: appended with each id whose row was emitted."""
    from .fri_member_summary import HELD_REPLY
    from .saved_answers import UNKNOWN, retirement_markers
    if not ids:
        return []
    found = {row['id']: dict(row) for row in db.execute(
        f'SELECT {TURN_COLUMNS} FROM chat_turns WHERE guild_id=? AND channel_id=? AND user_id=? AND at>=? '
        f'AND id IN ({placeholders(ids)})', (guild, channel, user, now - RETENTION, *ids))}
    turns = []
    for id in ids:
        turn = found.get(id)
        if turn is None:
            continue
        turn['provenance'] = json.loads(turn['provenance'] or '[]')
        if current_provenance(db, turn['provenance']):
            turns.append(turn)
    for turn in turns:
        retire_turn(turn, lapses, guild)
        if emitted is not None:
            emitted.append(turn['id'])
        turn.pop('id')  # Provenance stays: replies built on this history inherit it.
        if not turn.pop('verbatim') and turn['reply'] in retirement_markers():
            turn['answer_id'] = None
        if turn.pop('answer_messages_unknown'):
            turn['reply'], turn['answer_id'] = UNKNOWN, None
        drew = summaries_of(turn)
        for key in ('user_id', 'summary_generation', 'summary_dependencies'):
            turn.pop(key)
        if drew and any(lapses.held(guild, item['user_id']) for item in drew):  # Withheld while one is (fri#355).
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
    return turns


# --- notes ----------------------------------------------------------------------------------------------------------

def personal_enabled(db, user):
    row = db.execute('SELECT enabled FROM personal_preferences WHERE user_id=?', (user,)).fetchone()
    return bool(row[0]) if row else True


NOTE_COLUMNS = 'id,category,evidence,provenance,origin,sources,sources_at,at'


def note_ids(db, now, guild, channel, user, profiles):
    """Per scope (the profile, then this conversation), the newest notes that still stand, within the limit."""
    from .fri_memory import TTL
    ids = {}
    for scope in ((SERVER, channel) if profiles else (channel,)):
        ids[scope] = []
        for row in db.execute('SELECT id,provenance FROM personal_notes WHERE guild_id=? AND channel_id=? AND user_id=? '
                              "AND at>=? AND (? OR provenance IS NULL OR provenance='[]') ORDER BY at DESC",
                              (guild, scope, user, now - TTL, profiles)):
            if not row['provenance'] or row['provenance'] == '[]' or current_provenance(db, json.loads(row['provenance'])):
                ids[scope].append(row['id'])
                if len(ids[scope]) == limit(scope):
                    break
    return ids


def note_rows(db, now, guild, user, ids, profiles, origins, sources, emitted=None):
    """emitted: a dict, each scope's ids that were emitted appended under it."""
    from .fri_memory import TTL
    notes = []
    for scope, scoped in ids.items():
        found = {row['id']: row for row in db.execute(
            f'SELECT {NOTE_COLUMNS} FROM personal_notes WHERE guild_id=? AND channel_id=? AND user_id=? AND at>=? '
            f"AND id IN ({placeholders(scoped)}) AND (? OR provenance IS NULL OR provenance='[]')",
            (guild, scope, user, now - TTL, *scoped, profiles))} if scoped else {}
        for id in scoped:
            r = found.get(id)
            if r is None or (r['provenance'] and r['provenance'] != '[]' and
                             not current_provenance(db, json.loads(r['provenance']))):
                continue
            if emitted is not None:
                emitted.setdefault(scope, []).append(id)
            notes.append({'category': r['category'], 'evidence': r['evidence'],
                          'scope': 'server' if scope == SERVER else 'here',
                          **({'provenance': json.loads(r['provenance'] or '[]')} if profiles else {}),
                          **({'origin': r['origin'] if scope == SERVER else None} if origins else {}),
                          **({'sources': learned(r)} if sources else {})})
    return notes


def personal_context(db, guild, channel, user, profiles=True, origins=False, sources=False, now=None):
    """The member's profile and this conversation's own notes: never another conversation's.

    An older Fri (profiles=False) gets only this conversation's notes, within the bounds it was built for.
    origins: each note also says where a profile note was said (see `context`), for Fri to recheck.
    sources: and the messages it was learned from, None if unknown (see `context`).

    With profiles, each note says whose words were in view when it was learned: a reply built on it inherits them, as a
    reply built on an exchange does. An older Fri can't carry that, so it gets only the notes that drew on no one else,
    or that it can't tell, as it always has. A note of unknown provenance (saved before profiles, or by a turn that
    didn't say) is a conversation note: it shows only where it was said, and so does a reply built on it, as before.
    """
    now = time.time() if now is None else now
    ids = note_ids(db, now, guild, channel, user, profiles)
    return {'enabled': personal_enabled(db, user), 'notes': note_rows(db, now, guild, user, ids, profiles, origins, sources)}


# --- the other parts -------------------------------------------------------------------------------------------------

def pending_row(db, now, lapses, guild, conversation, user, revision):
    """The pending question, if it stands: not expired, not stale, and not the words of a reply that was retired or is
    held with the summary it drew on. Its key: (conversation, the message that asked)."""
    body, _ = pending_standing(db, guild, conversation, user, revision, now, now - HORIZON)
    if body is None:
        return None
    asked = str((body.get('source') or {}).get('id', ''))
    where = "guild_id=? AND user_id=? AND at>=? AND json_extract(NULLIF(source,''),'$.id')=?"
    # fri_member_summary._retire deleted the question of any turn it retired, in whatever conversation it was.
    if any(retires(row, lapses, guild) for row in db.execute(
            f'SELECT user_id,summary_generation,summary_dependencies FROM chat_turns WHERE {where}',
            (guild, user, now - RETENTION, asked))):
        return None
    # The question is the model's words, so it waits with a summary its turn drew on that is held (fri#355).
    if any(lapses.held(guild, item['user_id']) for row in db.execute(
            f'SELECT user_id,summary_generation,summary_dependencies FROM chat_turns WHERE {where} AND channel_id=?',
            (guild, user, now - RETENTION, asked, conversation)) for item in summaries_of(row)):
        return None
    return body


def fact_ids(db, guild):
    return [row[0] for row in db.execute('SELECT id FROM memories WHERE guild_id=? ORDER BY created DESC LIMIT ?',
                                         (guild, FACTS))]


def fact_rows(db, guild, ids, emitted=None):
    found = dict(db.execute(f'SELECT id,body FROM memories WHERE guild_id=? AND id IN ({placeholders(ids)})', (guild, *ids))) \
        if ids else {}
    if emitted is not None:
        emitted.extend(id for id in ids if id in found)
    return [found[id] for id in ids if id in found]


def research_ids(db, now, guild, channel, user, strict=False):
    return [row[0] for row in db.execute(
        f'SELECT id FROM web_research WHERE guild_id=? AND channel_id=? AND user_id=? AND created{">" if strict else ">="}? '
        'ORDER BY id DESC LIMIT ?', (guild, channel, user, now - RESEARCH, RESEARCH_ITEMS))]


def research_rows(db, now, guild, channel, user, ids, strict=False, emitted=None):
    found = dict(db.execute(
        f'SELECT id,receipt FROM web_research WHERE guild_id=? AND channel_id=? AND user_id=? '
        f'AND created{">" if strict else ">="}? AND id IN ({placeholders(ids)})', (guild, channel, user, now - RESEARCH, *ids))) \
        if ids else {}
    if emitted is not None:
        emitted.extend(id for id in ids if id in found)
    return [json.loads(found[id]) for id in ids if id in found]


def elsewhere_turns(db, now, guild, conversation, user, ids=None):
    """The member's own words said to Fri in the server's other everyone-readable conversations lately, oldest first, that
    still stand (see `Store._elsewhere`'s old docstring: only their own words, never Fri's replies, never a private one).
    ids: only these, and with no selection window (the 12 hours picked them): each is still kept (`RETENTION`) and
    eligible, nothing more."""
    since = now - ELSEWHERE_SECONDS
    # A member keeps a few exchanges per conversation, so every candidate is read before the latest are picked.
    where = 'at>?' if ids is None else f'at>=? AND id IN ({placeholders(ids)})'
    turns = [dict(row) for row in db.execute(
        "SELECT id,channel_id AS conversation_id,input,at,provenance,source,burst FROM chat_turns "
        "WHERE guild_id=? AND user_id=? AND audience='server' AND channel_id LIKE 'public:%' AND channel_id<>? "
        f"AND response_kind='reply' AND attributed=1 AND {where} ORDER BY id",
        (guild, user, conversation, since if ids is None else now - RETENTION, *(ids or ())))]
    for turn in turns:  # When the member said it, not when the reply was saved.
        if turn['source']:
            turn['at'] = min(turn['at'], ChatSource.model_validate_json(turn['source']).timestamp().timestamp())
    kept = []
    for turn in turns:
        turn['provenance'] = json.loads(turn['provenance'] or '[]')
        if (ids is not None or turn['at'] > since) and current_provenance(db, turn['provenance']):
            kept.append(turn)
    return sorted(kept, key=lambda turn: turn['at'])


def elsewhere_ids(db, now, guild, conversation, user):
    return [turn['id'] for turn in elsewhere_turns(db, now, guild, conversation, user)[-ELSEWHERE_TURNS:]]


def elsewhere_rows(db, now, guild, conversation, user, ids, sources, emitted=None):
    turns = elsewhere_turns(db, now, guild, conversation, user, ids)
    if emitted is not None:
        emitted.extend(turn['id'] for turn in turns)
    return [{**{key: turn[key] for key in ('conversation_id', 'input', 'at', 'provenance')},
             **({'messages': messages_of(turn)} if sources else {})}
            for turn in turns]


OPEN = ("'awaiting_owner','queued','building','review','approved','deploying'")


def request_ids(db, now, guild, user):
    return [row[0] for row in db.execute(
        f"SELECT id FROM jobs WHERE guild_id=? AND user_id=? AND (state IN ({OPEN}) OR updated>?) "
        f'ORDER BY state IN ({OPEN}) DESC, updated DESC LIMIT ?', (guild, user, now - 7 * 86400, REQUESTS))]


def request_rows(db, conversation, guild, user, ids, emitted=None):
    """The member's open or recently settled requests, so Fri knows what they're waiting on.

    Only the requester and the owner see request text in the panel, so titles appear only in
    the member's private conversation, and only for requests known to hold just their own words.
    Open requests come first: settled ones never crowd out what the member is still waiting on.
    """
    from .privacy import clean
    found = {row['id']: row for row in db.execute(
        'SELECT id,kind,state,created,updated,body,provenance,attributed,source_id FROM jobs WHERE guild_id=? AND '
        f'user_id=? AND id IN ({placeholders(ids)})', (guild, user, *ids))} if ids else {}
    requests = []
    for id in ids:
        row = found.get(id)
        if row is None:
            continue
        item = {key: row[key] for key in ('id', 'kind', 'state', 'created', 'updated')}
        if row['source_id'].startswith('erased:'):
            item['withdrawn'] = True  # Its text was removed after a privacy change: not the owner's decision, no title.
        elif conversation.startswith('private:') and row['attributed'] and row['provenance'] == '[]':
            item['title'] = clean((row['body'] or '').strip().split('\n')[0], 100)
        requests.append(item)
        if emitted is not None:
            emitted.append(id)
    return requests


# --- open loops ------------------------------------------------------------------------------------------------------

# One definition of each transition of a reminder, used by the read's projection and by the pass's writes (read_passes), in
# trunk's order. fri_member_summary.retire_writes (pinned) cancels a reminder that wasn't going out and clears its words; the
# prune settles an abandoned claim and deletes what expired. Which of the two comes first depends on where the lapse was
# found: before the loops (the member's own summary, or one their six newest exchanges drew on), it cancels; in the loops
# (a reminder's own dependency), the prune has already settled the claim to `failed`, which keeps its day and its place.

CANCELLABLE = ('pending', 'scheduled', 'claimed')


def cancel_state(state):
    """retire_writes' change of state: a reminder not yet going out is cancelled."""
    return 'cancelled' if state in CANCELLABLE else state


def settle_reminder(row, state, now):
    """Social.prune's two updates of a reminder: the state it settles to, and its new retention."""
    expires = row['expires']
    if state == 'pending' and row['created'] < now - PENDING_REMINDER:
        state = 'expired'
    if state in ('claimed', 'sending') and row['lease_until'] < now:
        state = 'uncertain' if state == 'sending' else 'failed'
        expires = max(expires, row['lease_until'] + LOOP_SETTLED_SECONDS)
    return state, expires


def reminder_state(row, now, retired=False, early=False):
    """The state a reminder has after the transitions the old handler made, or None where it would be deleted.
    retired: a summary it depends on lapsed (its words go too). early: that lapse was found before the loops."""
    state = row['state']
    if early:
        state = cancel_state(state)
    state, expires = settle_reminder(row, state, now)
    if expires < now and not (state in ('claimed', 'sending') and row['lease_until'] >= now):  # Social.prune's delete
        return None
    return cancel_state(state) if retired else state


def summaries_drawn_on(db, now, guild, conversation, user):
    """Whose summaries the member's own summary and their six newest saved exchanges here may have drawn on: the lapses the
    old handler found before the loops, in `chat_context`'s own order (the summary read, then the dependencies' check)."""
    users = {user}
    for row in db.execute('SELECT user_id,summary_generation,summary_dependencies FROM chat_turns WHERE guild_id=? AND '
                          'channel_id=? AND user_id=? AND at>=? ORDER BY id DESC LIMIT ?',
                          (guild, conversation, user, now - RETENTION, TURNS)):
        users |= {item['user_id'] for item in summaries_of(row)}
    return users


def early_reminders(db, lapses, now, guild, user, place):
    """The member's reminders in this DM that depend on a lapsed summary the old handler found before the loops."""
    early = {who for who in summaries_drawn_on(db, now, guild, 'private:' + place, user) if lapses(guild, who)}
    return {row[0] for row in db.execute(
        'SELECT d.reminder_id,d.user_id FROM fri_reminder_dependencies d JOIN fri_reminders r ON r.id=d.reminder_id '
        'WHERE r.guild_id=? AND r.user_id=? AND r.dm_id=?', (guild, user, place)) if row[1] in early}


def cancel_early(db, lapses, now):
    """The pass's write for those reminders in every DM: cancelled before the prune sees them, as the old handler did."""
    for guild, user, place in db.execute(
            'SELECT DISTINCT r.guild_id,r.user_id,r.dm_id FROM fri_reminders r JOIN fri_reminder_dependencies d '
            'ON d.reminder_id=r.id WHERE fri_lapsed(d.guild_id,d.user_id)').fetchall():
        ids = sorted(early_reminders(db, lapses, now, guild, user, place))
        if ids:
            db.execute(f"UPDATE fri_reminders SET state='cancelled' WHERE state IN {CANCELLABLE} AND id IN ({placeholders(ids)})", ids)


def retired_items(db, lapses, table, items, args):
    """fri_member_summary.retire_writes: of these saved work or reminders (items: SQL selecting their IDs), those that depend
    on a summary that lapsed."""
    key = dict(WRITES).get(table)
    if key is None or table not in {name for name, _ in writes(db)}:
        return set()
    return {row[0] for row in db.execute(f'SELECT {key},guild_id,user_id FROM {table} WHERE {key} IN ({items})', args)
            if lapses(row[1], row[2])}


def held_items(db, table, items, args):
    """fri_member_summary.held_writes, after the retirement: a lapsed summary is gone and not held, and a retired item has
    lost every link of its dependencies (retire_writes deletes them), so none of them holds it any more. Its writer's own
    summary, kept apart, still does."""
    key = dict(WRITES).get(table)
    if key is None or table not in {name for name, _ in writes(db)}:
        return set()
    queries = [(f'SELECT d.{key} FROM {table} d WHERE d.{key} IN ({items}) AND {{held}} AND d.{key} NOT IN '
                f'(SELECT {key} FROM {table} WHERE fri_lapsed(guild_id,user_id))', 'd', args)]
    if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='fri_own_summary_writes'").fetchone():
        queries.append((f'SELECT o.item FROM fri_own_summary_writes o WHERE o.kind=? AND o.item IN ({items}) AND {{held}}',
                        'o', (table, *args)))
    found = set()
    for sql, alias, params in queries:
        holding = HOLDING.format(guild=f'{alias}.guild_id', user=f'{alias}.user_id')
        found |= {row[0] for row in db.execute(
            sql.format(held=f'{holding} AND NOT fri_lapsed({alias}.guild_id,{alias}.user_id)'), params)}
    return found


def listed(row, state, now):
    """Whether a reminder in `state` is one the loops list: one still to come, or one settled within the day it keeps.
    A settled one stays a day from when it settled: delivery stamps lease_until (two minutes on) when it claims and sends,
    so a late send after an outage doesn't vanish the moment it goes out."""
    return state in ACTIVE or (state in ('sent', 'failed', 'uncertain') and
                               max(row['due'], row['lease_until']) > now - LOOP_SETTLED_SECONDS)


REMINDER_COLUMNS = 'id,body,due,local_time,timezone,state,revision,expires,created,lease_until'


def reminder_ids(db, now, guild, user, place, retired, early):
    """The DM's reminders to list: the newest five by the old order (those still to come first, then by due time; a tie
    keeps the order they were saved in, as the old scan left it), among those the prune leaves."""
    candidates = []
    for row in db.execute(f'SELECT {REMINDER_COLUMNS} FROM fri_reminders WHERE guild_id=? AND user_id=? AND dm_id=? '
                          'ORDER BY rowid', (guild, user, place)):
        state = reminder_state(row, now, row['id'] in retired, row['id'] in early)
        if state is not None and listed(row, state, now):
            candidates.append((state not in ACTIVE, row['due'], row['id']))
    return [id for *_, id in sorted(candidates, key=lambda c: c[:2])[:LOOP_ITEMS]]


def reminder_rows(db, now, guild, user, place, ids, revision, retired, early, held, emitted=None):
    found = {row['id']: row for row in db.execute(
        f'SELECT {REMINDER_COLUMNS} FROM fri_reminders WHERE guild_id=? AND user_id=? AND dm_id=? '
        f'AND id IN ({placeholders(ids)})', (guild, user, place, *ids))} if ids else {}
    reminders = []
    for id in ids:
        row = found.get(id)
        state = row and reminder_state(row, now, id in retired, id in early)
        if state is None or id in held or not listed(row, state, now):
            continue
        # Confirming and delivering both check the privacy revision: a change since then means it never goes out.
        if state in ('pending', 'scheduled', 'claimed') and row['revision'] != revision:
            state = 'will_not_send'
        if emitted is not None:
            emitted.append(id)
        reminders.append({'text': '' if id in retired else row['body'], 'due': row['due'],
                          'local_time': row['local_time'], 'timezone': row['timezone'], 'state': state})
    return reminders


def work_ids(db, now, guild, user, conversation):
    return [row[0] for row in db.execute(
        "SELECT id FROM fri_work WHERE guild_id=? AND user_id=? AND scope=? AND state='open' AND expires>=? "
        'ORDER BY updated DESC LIMIT ?', (guild, user, conversation, now, LOOP_ITEMS))]


def work_rows(db, now, guild, user, conversation, ids, retired, held, emitted=None):
    """The drafts' titles; one that drew on a summary since lapsed keeps a breadcrumb, one that depends on a held one
    is left out."""
    found = {row['id']: row for row in db.execute(
        "SELECT id,title,updated FROM fri_work WHERE guild_id=? AND user_id=? AND scope=? AND state='open' AND expires>=? "
        f'AND id IN ({placeholders(ids)})', (guild, user, conversation, now, *ids))} if ids else {}
    rows = []
    for id in ids:
        row = found.get(id)
        if row is None or id in held:
            continue
        if emitted is not None:
            emitted.append(id)
        rows.append({'title': WORK_TITLE if id in retired else row['title'], 'updated': row['updated']})
    return rows


def plan_card(db, now, guild, user, place, id):
    """One game night's card, or None where it isn't one the loops show: expired, a pending one past its time, or already
    happened."""
    row = db.execute('SELECT state,created FROM fri_plans WHERE id=? AND guild_id=? AND user_id=? AND channel_id=? '
                     "AND state IN ('pending','open','finalized') AND expires>=?", (id, guild, user, place, now)).fetchone()
    if row is None or (row['state'] == 'pending' and row['created'] < now - PENDING_REMINDER):
        return None  # Social.prune expired it
    plan = Social.plan_row(db, id)
    chosen = plan['slots'][plan['selected']] if plan['state'] == 'finalized' else None
    if (chosen if chosen is not None else max(plan['slots'])) < now - LOOP_UNDERWAY_SECONDS:
        return None  # It already happened.
    # The card's own counts, which everyone in the channel sees; never who chose what.
    return {'title': plan['title'], 'state': plan['state'], 'timezone': plan['timezone'], 'options': plan['slots'],
            'available': plan['available'], 'chosen': chosen, 'rsvps': plan['rsvps'] if chosen is not None else None}


def plan_ids(db, now, guild, user, place):
    """The game nights shown, newest first: the first five that are still cards (the list is cut after those that already
    happened go)."""
    ids = []
    for row in db.execute('SELECT id FROM fri_plans WHERE guild_id=? AND user_id=? AND channel_id=? '
                          "AND state IN ('pending','open','finalized') AND expires>=? ORDER BY created DESC", (guild, user, place, now)):
        if plan_card(db, now, guild, user, place, row['id']) is not None:
            ids.append(row['id'])
            if len(ids) == LOOP_ITEMS:
                break
    return ids


def plan_rows(db, now, guild, user, place, ids, emitted=None):
    cards = []
    for id in ids:
        card = plan_card(db, now, guild, user, place, id)
        if card is not None:
            cards.append(card)
            if emitted is not None:
                emitted.append(id)
    return cards


def open_loops(db, lapses, guild, conversation, user, revision, enabled=True):
    """The member's own unfinished things that belong to this conversation, so Fri knows them without a tool.

    Each shows only where the member already sees it: reminders in the DM they were made in, saved work in
    its own conversation, and game-night cards they organized in the channel the card is in. Nothing here
    crosses into another conversation, and nothing holds another member's words or choices. A kind that
    can't show in this conversation is None, so an empty list never reads as "none anywhere". A private /fri
    panel looks like a DM here, so its reminder list is empty, and Fri, which knows a DM from a panel, nulls it.

    Each kind reads the clock once, for both halves of its part.
    """
    kind, _, place = conversation.partition(':')
    reminders = [] if kind == 'private' else None
    game_nights = [] if kind == 'public' else None
    used = {'reminders': [], 'saved_work': [], 'game_nights': []}
    if not enabled:  # Memory off: Fri keeps none of these, and forget-me erased them.
        return {'reminders': reminders, 'saved_work': [], 'game_nights': game_nights}, used
    held = set()  # What shows here holds nothing of a summary since lapsed (gene #158), nor of one held back until it's read
    # again: those are left out meanwhile (HumanMint/fri#355).
    if kind == 'private':
        now = clock()
        mine = 'SELECT id FROM fri_reminders WHERE guild_id=? AND user_id=? AND dm_id=?'
        retired = retired_items(db, lapses, 'fri_reminder_dependencies', mine, (guild, user, place))
        early = early_reminders(db, lapses, now, guild, user, place) & retired
        held |= held_items(db, 'fri_reminder_dependencies', mine, (guild, user, place))
        ids = reminder_ids(db, now, guild, user, place, retired, early)
        reminders = reminder_rows(db, now, guild, user, place, ids, revision, retired, early, held, used['reminders'])
    now = clock()
    mine = "SELECT id FROM fri_work WHERE guild_id=? AND user_id=? AND scope=? AND state='open'"
    retired = retired_items(db, lapses, 'fri_work_dependencies', mine, (guild, user, conversation))
    held |= held_items(db, 'fri_work_dependencies', mine, (guild, user, conversation))
    ids = work_ids(db, now, guild, user, conversation)
    saved_work = work_rows(db, now, guild, user, conversation, ids, retired, held, used['saved_work'])
    if kind == 'public':
        now = clock()
        game_nights = plan_rows(db, now, guild, user, place, plan_ids(db, now, guild, user, place), used['game_nights'])
    return {'reminders': reminders, 'saved_work': saved_work, 'game_nights': game_nights}, used


# --- settings and the spend guard --------------------------------------------------------------------------------------

def setting(db, key):
    return db.execute('SELECT value FROM settings WHERE key=?', (key,)).fetchone()[0]


def month_bounds(at):
    """The UTC month holding the instant `at`, as `[start, next_start)` in epoch seconds. A cost belongs to the month whose
    bounds hold its stored stamp, compared as the float it is: SQL's strftime rounds a stamp in the last milliseconds into the
    next month, which put a November cost into December."""
    moment = time.gmtime(at)  # floors
    start = calendar.timegm((moment.tm_year, moment.tm_mon, 1, 0, 0, 0))
    year, month = (moment.tm_year + 1, 1) if moment.tm_mon == 12 else (moment.tm_year, moment.tm_mon + 1)
    return float(start), float(calendar.timegm((year, month, 1, 0, 0, 0)))


def month_name(start):
    return time.strftime('%Y-%m', time.gmtime(start))


COSTS = (('chat_usage_cost', 'chat_usage', 'at'), ('usage_cost', 'usage', 'created'))


def spent_in(db, start, end):
    """What Claude cost, in micro-dollars, in `[start, end)`, by each usage row's own stamp."""
    return sum(db.execute(
        f"SELECT coalesce(sum(c.cost_micros),0) FROM {cost} c JOIN {table} u ON u.attempt_id=c.attempt_id "
        f"WHERE c.provider='claude' AND u.{at}>=? AND u.{at}<?", (start, end)).fetchone()[0] for cost, table, at in COSTS)


def recent_months(now):
    """The starts of this UTC month and the one before it: the months a pass reconciles. A crossing missed at a rollover is
    the previous month's; nothing older is ever read for its guard, and scanning every month's rows each pass costs more
    as the usage tables grow."""
    this = month_bounds(now)[0]
    return [month_bounds(this - 1)[0], this]


def spend(db, now):
    """This UTC month, and what Claude cost in it, in micro-dollars."""
    start, end = month_bounds(now)
    return month_name(start), spent_in(db, start, end)


def providers(db, now):
    """The owner's choice and whether this month's spend rules out any Claude attempt. The audit row that says so is
    written where the spend is (`Store._record_spend_guard`), never here."""
    chosen = setting(db, 'model_provider')
    guarded = spend(db, now)[1] >= CLAUDE_SOFT_LIMIT
    return {'provider': 'chatgpt' if guarded else chosen, 'model_provider': chosen,
            'claude_chat_model': setting(db, 'claude_chat_model'), 'claude_spend_guard': guarded}


# --- the read ----------------------------------------------------------------------------------------------------------

def member_summary(db, lapses, guild, user):
    """With its generation, which a turn that drew on it sends back (gene #91). Read first: a withdrawal between
    the two reads leaves the turn the older one, which it then fails on."""
    current = generation(db, guild, user)
    row = summary_row(db, guild, user)
    row = None if row is None or lapses(guild, user) or lapses.held(guild, user) else row
    summary = view(row)
    # Its key: whose, which build (`through`) and the generation sent with it; None when there is none to send.
    return summary and {**summary, 'generation': current}, row and (guild, user, row['through'], current)


def context(db, guild, conversation, user, profiles=True, summaries=False, sources=False, dependencies=False):
    """profiles=False is an older Fri: only this conversation's notes, as before profiles existed.

    summaries: a Fri that knows the member summary, which it alone may pass to its model and recheck.
    An older one never gets it, so it can't reach a model that wasn't told what it is.
    sources: a Fri that keeps what a withdrawn message taught out of its requests until its withdrawal lands (fri
    #215). Each note's messages come beside the notes, never in them (an older Fri passes the notes to its model
    whole), and each exchange elsewhere names its own. Everything else is as it was.
    dependencies: a Fri whose turn depends on what its saved history drew on (fri #216). Each saved exchange whose
    reply drew on a member's summary, the member's own or another's through Fri's earlier replies, names those
    summaries with their generations (`summaries`), as the sources lookup does. Fri's model reads none of it.

    Each part reads the clock once for both its halves (`clock()`), in the old handler's order (`ORDER`).
    """
    lapses = Lapses(db)
    used = {}
    channel = conversation  # a conversation's rows are filed under its id
    enabled = personal_enabled(db, user)
    now = clock()
    note_map = note_ids(db, now, guild, channel, user, profiles)
    used['notes'] = {}
    notes = note_rows(db, now, guild, user, note_map, profiles, profiles, sources, used['notes'])
    profile = {'enabled': enabled, 'notes': notes}
    # Where each profile note was said, beside the notes rather than in them: an older Fri passes the notes to its
    # model whole. A newer one drops a note said where not everyone can read now (fri #98).
    origins = [note.pop('origin') for note in notes] if profiles else None
    learned_from = [note.pop('sources') for note in notes] if sources else None
    summary = None
    if summaries and enabled:
        summary, used['member_summary'] = member_summary(db, lapses, guild, user)
    row = db.execute('SELECT revision FROM chat_revisions WHERE user_id=?', (user,)).fetchone()
    revision = row[0] if row else 0
    used['revision'] = (user,)
    now = clock()
    turn_ids = saved_turn_ids(db, now, guild, channel, user)
    used['turns'] = []
    turns = turn_rows(db, now, lapses, guild, channel, user, turn_ids, dependencies, used['turns'])
    pending = pending_row(db, clock(), lapses, guild, channel, user, revision)
    used['pending'] = (guild, channel, user, str((pending['source'] or {}).get('id', ''))) if pending else None
    used['facts'] = []
    facts = fact_rows(db, guild, fact_ids(db, guild), used['facts'])
    elsewhere = []
    if profiles and enabled:
        used['elsewhere'] = []
        now = clock()
        elsewhere = elsewhere_rows(db, now, guild, conversation, user, elsewhere_ids(db, now, guild, conversation, user),
                                   sources, used['elsewhere'])
    requests = []
    if enabled:
        used['requests'] = []
        now = clock()
        requests = request_rows(db, conversation, guild, user, request_ids(db, now, guild, user), used['requests'])
    loops, used['loops'] = open_loops(db, lapses, guild, conversation, user, revision, enabled)
    used['web_research'] = []
    now = clock()
    research = research_rows(db, now, guild, channel, user, research_ids(db, now, guild, channel, user),
                             emitted=used['web_research'])
    response = {'pending': pending, 'turns': turns, 'facts': facts, 'revision': revision,
                'elsewhere': elsewhere, 'requests': requests, 'loops': loops, 'web_research': research,
                'personal_memory': profile,
                **({'profile_origins': origins} if profiles else {}),
                **({'note_sources': learned_from} if sources else {}),
                **({'member_summary': summary} if summaries else {}),
                'model': setting(db, 'chat_model'), 'effort': setting(db, 'chat_effort'), **providers(db, clock())}
    return Read(response, used)


def mention_context(db, body):
    """A mention invitation's context: its grant and invitation checks are live and in front of it, in this read's own
    transaction (HTTPException, as the route raised it)."""
    from .fri_mentions import check
    row = check(db, body)
    enabled = personal_enabled(db, body.user_id)
    now = clock()
    ids = research_ids(db, now, body.guild_id, body.conversation_id, body.user_id, strict=True) if enabled else []
    emitted = []
    response = {'pending': None, 'turns': [], 'facts': [], 'revision': row['revision'],
                'web_research': research_rows(db, now, body.guild_id, body.conversation_id, body.user_id, ids,
                                              strict=True, emitted=emitted),
                'personal_memory': {'enabled': enabled, 'notes': []},
                'model': setting(db, 'chat_model'), 'effort': setting(db, 'chat_effort'), **providers(db, clock())}
    return Read(response, {'grant': row['token'], 'revision': (body.user_id,), 'web_research': emitted})


def read_context(store, body):
    """The route's answer for `body`, with the ids of the rows each part used. The caller has checked the scope (see
    `api.chat_context`)."""
    with store.connection(read=True) as db:
        if body.mention_grant:
            return mention_context(db, body)
        return context(db, body.guild_id, body.conversation_id, body.user_id, body.profiles, body.summaries,
                       body.sources, body.dependencies)
