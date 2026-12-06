"""Synthetic stores for `/chat/context`'s byte goldens (A-3b PR 1).

Every case is built at a frozen clock (T0) with deterministic ids, so its response is the same bytes on any run.
`tests/golden/state_context.json` holds what the route answered for each case before the handler body moved out of
`create_app`. Record again, only on a base that still has the old handler, with `python tests/state_context_cases.py`.

A case is a name, a builder that changes the seeded world to the state just past one boundary, and the request it is
read with. Everything is invented: ids, words and times.
"""

import itertools
import json
import re
import shutil
import sys
import tempfile
import time
import uuid
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).parent))

import state_world  # noqa: E402
from state_world import (  # noqa: E402
    CHANNEL,
    CONVERSATION,
    FRI,
    FRIEND,
    GUILD,
    USER,
    make,
    seed,
    src,
)

T0 = 1_796_400_000.0
DAY = 86400
FLAG_NAMES = ('profiles', 'summaries', 'sources', 'dependencies')
FLAGS = [dict(zip(FLAG_NAMES, on)) for on in itertools.product((False, True), repeat=4)]
ALL = FLAGS[-1]
DM = 'private:900'
GOLDEN = Path(__file__).parent / 'golden' / 'state_context.json'
ANSWER_KEY = re.compile(r'turn:[0-9a-f]{32}')


def flag_key(flags):
    return ''.join(name[0] if flags.get(name) else '-' for name in FLAG_NAMES)


class Clock:
    def __init__(self, now=T0):
        self.now = now

    def __call__(self):
        return self.now


_ids = itertools.count(1)


def reset_ids():
    """Each store counts its ids from 1, so a case's bytes don't depend on which cases were built before it."""
    global _ids
    _ids = itertools.count(1)


class Frozen:
    """T0 as the clock, uuids that count, and the world's source times shifted to T0."""

    def __enter__(self):
        self.clock = Clock()
        gmtime = time.gmtime
        self.patches = [
            patch.object(time, 'time', self.clock),
            patch.object(time, 'gmtime', lambda at=None: gmtime(self.clock() if at is None else at)),
            patch.object(uuid, 'uuid4', lambda: SimpleNamespace(hex=f'{next(_ids):032x}')),
            patch.object(state_world, 'SHIFT', T0 - state_world.NOW),
        ]
        for p in self.patches:
            p.start()
        return self

    def __exit__(self, *exc):
        for p in reversed(self.patches):
            p.stop()


def sql(store, statement, *args):
    with store.connection() as db:
        db.execute(statement, args)


def many(store, *statements):
    with store.connection() as db:
        for statement, *args in statements:
            db.execute(statement, args)


# --- builders: each takes (store, client) on a seeded world -------------------------------------------------------------

def nothing(store, client):
    pass


def turn_boundary(store, client):  # 7 days to the second: one just past goes, one on the line stays
    many(store, ('UPDATE chat_turns SET at=? WHERE input=?', T0 - 7 * DAY - 1, 'i love chess'),
         ('UPDATE chat_turns SET at=? WHERE input=?', T0 - 7 * DAY, 'and yeah'))


def research_boundary(store, client):
    many(store, ('UPDATE web_research SET created=?', T0 - DAY - 1),
         ("INSERT INTO web_research(guild_id,user_id,channel_id,created,receipt) VALUES (?,?,?,?,?)",
          GUILD, USER, CONVERSATION, T0 - DAY, json.dumps({'query': 'on the line', 'answer': 'kept', 'checked_at': '2026-11-29T00:00:00+00:00',
                                                          'sources': ['https://example.com/a']})))


def note_boundary(store, client):
    from fri.state.fri_memory import TTL
    many(store, ('UPDATE personal_notes SET at=? WHERE evidence=?', T0 - TTL - 1, 'i love chess'),
         ('UPDATE personal_notes SET at=? WHERE evidence=?', T0 - TTL, 'i like jazz'))


def friend_moved(store, client):  # the friend's privacy revision moved: the turn and the note that drew on their words
    many(store, ("UPDATE personal_notes SET provenance=? WHERE evidence='i love chess'", json.dumps([{'user_id': FRIEND, 'revision': 0}])),
         ('INSERT INTO chat_revisions VALUES (?,1)', FRIEND))


def friend_memory_off(store, client):
    many(store, ("UPDATE personal_notes SET provenance=? WHERE evidence='i love chess'", json.dumps([{'user_id': FRIEND, 'revision': 0}])),
         ('INSERT INTO personal_preferences VALUES (?,0)', FRIEND))


def member_memory_off(store, client):
    sql(store, 'INSERT INTO personal_preferences VALUES (?,0)', USER)


def drew_on_summaries(store):
    """The member's own summary (generation 0) under their replies, and the friend's under one reply."""
    many(store, ("UPDATE chat_turns SET summary_generation=0 WHERE input IN ('and yeah','i love chess')",),
         ("UPDATE chat_turns SET summary_dependencies=? WHERE input='what did sam mean'", json.dumps([{'user_id': FRIEND, 'generation': 0}])),
         ('INSERT INTO fri_member_summary_generations VALUES (?,?,0)', GUILD, USER),
         ('INSERT INTO fri_member_summary_generations VALUES (?,?,0)', GUILD, FRIEND),
         ('INSERT INTO fri_member_summaries VALUES (?,?,?,0,?,?,?,?)', GUILD, FRIEND, 'likes chess', '[]', json.dumps([CONVERSATION]), T0 - 10, T0 - 10))


def summary_boundary(refreshed):
    from fri.state.fri_member_summary import TTL

    def build(store, client):
        drew_on_summaries(store)
        many(store, ('UPDATE fri_member_summaries SET refreshed=? WHERE user_id=?', T0 - TTL + refreshed, USER),
             ('UPDATE fri_member_summaries SET refreshed=? WHERE user_id=?', T0 - TTL + refreshed, FRIEND))
    return build


def summary_privacy_moved(store, client):  # built under revision 0, now 1: gone, with the replies that drew on it
    drew_on_summaries(store)
    sql(store, 'INSERT INTO chat_revisions VALUES (?,1)', USER)


def summary_provenance_moved(store, client):
    drew_on_summaries(store)
    many(store, ('UPDATE fri_member_summaries SET provenance=? WHERE user_id=?', json.dumps([{'user_id': '303', 'revision': 0}]), FRIEND),
         ('INSERT INTO chat_revisions VALUES (?,2)', '303'))


def hold(store, user):
    many(store, ('INSERT INTO fri_member_summary_rechecks VALUES (?,?,(SELECT through FROM fri_member_summaries WHERE guild_id=? AND user_id=?),?,1,?,0)',
                 GUILD, user, GUILD, user, T0 - 5, ''))


def summary_held(store, client):
    drew_on_summaries(store)
    hold(store, USER)
    hold(store, FRIEND)


def summary_held_and_expired(store, client):  # a hold doesn't keep an expired summary
    summary_boundary(-1)(store, client)
    hold(store, USER)
    hold(store, FRIEND)


def pending_boundary(offset):
    from fri.state.fri_pending import TTL

    def build(store, client):
        sql(store, 'UPDATE chat_pending SET created=?', T0 - TTL + offset)
    return build


def pending_friend_moved(store, client):
    sql(store, 'INSERT INTO chat_revisions VALUES (?,1)', FRIEND)


def pending_after_lapse(store, client):  # the turn that left the question drew on a summary that has lapsed
    summary_boundary(-1)(store, client)
    sql(store, "UPDATE chat_turns SET summary_generation=0 WHERE input='look up the rules for chess castling'")


def pending_held(store, client):  # its turn drew on a held summary
    drew_on_summaries(store)
    many(store, ("UPDATE chat_turns SET summary_generation=0 WHERE input='look up the rules for chess castling'",))
    hold(store, USER)


def pending_after_erasure(store, client):  # asked before the member last turned memory off
    many(store, ('INSERT INTO personal_erasures VALUES (?,?)', USER, T0 - 1),
         ('INSERT INTO personal_erasure_times VALUES (?,?,?)', USER, T0 - 1, T0 + 5000))


def spend(store, client):  # this UTC month's Claude spend at the soft limit: the read says so and writes it down
    from fri.state.store import CLAUDE_SOFT_LIMIT
    many(store, ("INSERT INTO chat_usage(attempt_id,model,effort,status,at) VALUES ('a1','m','high','ok',?)", T0),
         ("INSERT INTO chat_usage_cost VALUES ('a1','claude',?,NULL)", CLAUDE_SOFT_LIMIT))


def reminder(store, id, state, *, body='water the plant', due=T0 + 3600, created=T0 - 100, expires=T0 + DAY, lease_until=0,
             revision=0, dm='900', user=USER):
    sql(store, 'INSERT INTO fri_reminders VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
        id, GUILD, user, dm, body, '09:00', 'UTC', due, state, revision, 'src-' + id, '{}', '', created, expires, '', lease_until, '')


def reminders(store, client):
    reminder(store, 'r-pending-fresh', 'pending', body='fresh pending', created=T0 - 899)
    reminder(store, 'r-pending-old', 'pending', body='old pending', created=T0 - 901)
    reminder(store, 'r-scheduled', 'scheduled', body='scheduled', due=T0 + 60)
    reminder(store, 'r-scheduled-moved', 'scheduled', body='revision moved', revision=7, due=T0 + 70)
    reminder(store, 'r-claimed-live', 'claimed', body='claimed live', lease_until=T0 + 30, due=T0 + 80)
    reminder(store, 'r-claimed-gone', 'claimed', body='claimed gone', lease_until=T0 - 1, due=T0 - 5)
    reminder(store, 'r-sending-gone', 'sending', body='sending gone', lease_until=T0 - 1, due=T0 - 6)
    reminder(store, 'r-sent-in', 'sent', body='sent in', due=T0 - 7, lease_until=T0 - 86399, expires=T0 + 100)
    reminder(store, 'r-sent-out', 'sent', body='sent out', due=T0 - 8, lease_until=T0 - 86401, expires=T0 + 100)
    reminder(store, 'r-expired', 'scheduled', body='expired', expires=T0 - 1, due=T0 + 90)
    reminder(store, 'r-claimed-expired', 'claimed', body='claimed expired', expires=T0 - 1, lease_until=T0 + 5, due=T0 + 95)


def reminder_lapsed_dependency(store, client):
    reminders(store, client)
    summary_boundary(-1)(store, client)
    many(store, ('INSERT INTO fri_reminder_dependencies(reminder_id,guild_id,user_id,generation,revision) VALUES (?,?,?,0,0)', 'r-scheduled', GUILD, FRIEND),
         ('INSERT INTO fri_reminder_dependencies(reminder_id,guild_id,user_id,generation,revision) VALUES (?,?,?,0,0)', 'r-sent-in', GUILD, FRIEND),
         ('INSERT INTO fri_reminder_dependencies(reminder_id,guild_id,user_id,generation,revision) VALUES (?,?,?,0,0)', 'r-pending-fresh', GUILD, FRIEND))


def reminder_held_dependency(store, client):
    reminders(store, client)
    drew_on_summaries(store)
    hold(store, FRIEND)
    many(store, ('INSERT INTO fri_reminder_dependencies(reminder_id,guild_id,user_id,generation,revision) VALUES (?,?,?,0,0)', 'r-scheduled', GUILD, FRIEND),
         ('INSERT INTO fri_own_summary_writes VALUES (?,?,?,?)', 'fri_reminder_dependencies', 'r-claimed-live', GUILD, FRIEND))


def work(store, id, title, *, scope=CONVERSATION, expires=T0 + DAY, updated=T0 - 50):
    sql(store, "INSERT INTO fri_work VALUES (?,?,?,?,?,?,1,'open',0,?,?,?)", id, GUILD, USER, scope, title, 'body', T0 - 60, updated, expires)


def workspace(store, client):
    work(store, 'w-expired', 'expired draft', expires=T0 - 1)
    work(store, 'w-live', 'live draft')
    work(store, 'w-dependent', 'depends on a lapsed summary', updated=T0 - 40)
    work(store, 'w-held', 'depends on a held summary', updated=T0 - 30)
    drew_on_summaries(store)
    many(store, ('INSERT INTO fri_work_dependencies VALUES (?,?,?,0,0)', 'w-dependent', GUILD, '404'),
         ('INSERT INTO fri_member_summary_generations VALUES (?,?,0)', GUILD, '404'),
         ('INSERT INTO fri_member_summaries VALUES (?,?,?,0,?,?,?,?)', GUILD, '404', 'old', '[]', '[]', T0 - 31 * DAY, T0 - 31 * DAY),
         ('INSERT INTO fri_work_dependencies VALUES (?,?,?,0,0)', 'w-held', GUILD, FRIEND))
    hold(store, FRIEND)


def plan(store, id, state, *, created=T0 - 100, expires=T0 + DAY, slot=T0 + 3600, selected=-1):
    sql(store, 'INSERT INTO fri_plans VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)', id, GUILD, USER, CHANNEL, 'game ' + id,
        json.dumps([slot, slot + 600]), 'UTC', state, selected, 0, 'psrc-' + id, '{}', '', created, expires)
    many(store, ('INSERT INTO fri_plan_votes VALUES (?,?,?,?)', id, FRIEND, '[0]', 'going'),
         ('INSERT INTO fri_plan_votes VALUES (?,?,?,?)', id, '303', '[0,1]', 'maybe'))


def plans(store, client):
    plan(store, 'p-pending-fresh', 'pending', created=T0 - 899)
    plan(store, 'p-pending-old', 'pending', created=T0 - 901)
    plan(store, 'p-open', 'open')
    plan(store, 'p-finalized', 'finalized', selected=1)
    plan(store, 'p-expired', 'open', expires=T0 - 1)
    plan(store, 'p-underway', 'open', slot=T0 - 3 * 3600 + 5)
    plan(store, 'p-over', 'open', slot=T0 - 3 * 3600 - 700)


def claimed_lapsed(store, client):  # a claimed reminder whose lease ran out, on a summary that lapsed (Sol round 1, finding 2)
    summary_boundary(-1)(store, client)
    reminder(store, 'r-lapsed-claim', 'claimed', body='remind me about sam', lease_until=T0 - 1, due=T0 - 5)
    sql(store, 'INSERT INTO fri_reminder_dependencies(reminder_id,guild_id,user_id,generation,revision) VALUES (?,?,?,0,0)',
        'r-lapsed-claim', GUILD, FRIEND)


def reminder_ties(store, client):  # same due time: the order they were saved in, not their ids' (finding 8)
    reminder(store, 'z-first', 'scheduled', body='first saved', due=T0 + 60)
    reminder(store, 'a-second', 'scheduled', body='second saved', due=T0 + 60)


def reminder_tie_five(store, client):  # seven on one due time: which five fit is the tie's call
    for id in 'gfedcba':
        reminder(store, 'r-' + id, 'scheduled', body='saved ' + id, due=T0 + 60)


def ties(store, client):  # rows that share a sort key in facts, notes and drafts: the base's tie-break, whatever it was
    from fri.state.fri_memory import MAX_NOTES
    many(store, *[('INSERT INTO memories VALUES (?,?,?,?,?,?)', f'm{n:02d}', GUILD, f'tied fact {n:02d}', '', '9', T0)
                  for n in range(22, 0, -1)])
    many(store, *[('INSERT INTO personal_notes(guild_id,channel_id,user_id,category,evidence,at) VALUES (?,?,?,?,?,?)',
                   GUILD, CONVERSATION, USER, f'c{n:02d}', f'tied note {n:02d}', T0 - 5) for n in range(MAX_NOTES + 3, 0, -1)])
    for id in 'gfedcba':
        work(store, 'w-' + id, 'tied draft ' + id, updated=T0 - 5)


def depend(store, table, item, user):
    key = 'reminder_id' if table == 'fri_reminder_dependencies' else 'work_id'
    sql(store, f'INSERT INTO {table}({key},guild_id,user_id,generation,revision) VALUES (?,?,?,0,0)', item, GUILD, user)


def lapsed_friend(store):
    """The friend's summary has lapsed (31 days old), and no exchange of the member's drew on it: only what a reminder or a
    draft depends on names it, so a read finds the lapse in the loops, not before them (Sol round 2, finding 2)."""
    many(store, ('INSERT INTO fri_member_summary_generations VALUES (?,?,0)', GUILD, FRIEND),
         ('INSERT INTO fri_member_summaries VALUES (?,?,?,0,?,?,?,?)', GUILD, FRIEND, 'likes chess', '[]', json.dumps([CONVERSATION]),
          T0 - 31 * DAY, T0 - 31 * DAY))


def late_reminder(expires):
    def build(store, client):
        lapsed_friend(store)
        reminder(store, 'r-late', 'claimed', body='remind me about sam', lease_until=T0 - 1, due=T0 - 5, expires=expires)
        depend(store, 'fri_reminder_dependencies', 'r-late', FRIEND)
    return build


def lapsed_and_held(store):
    """A summary that lapsed (404's) and one held back until it's read again (the friend's)."""
    drew_on_summaries(store)
    many(store, ('INSERT INTO fri_member_summary_generations VALUES (?,?,0)', GUILD, '404'),
         ('INSERT INTO fri_member_summaries VALUES (?,?,?,0,?,?,?,?)', GUILD, '404', 'old', '[]', '[]', T0 - 31 * DAY, T0 - 31 * DAY))
    hold(store, FRIEND)


def draft_held_and_lapsed(store, client):  # depends on both: the retirement clears every link, so the hold goes with them
    work(store, 'w-both', 'depends on both', updated=T0 - 20)
    lapsed_and_held(store)
    depend(store, 'fri_work_dependencies', 'w-both', '404')
    depend(store, 'fri_work_dependencies', 'w-both', FRIEND)


def reminder_held_and_lapsed(store, client):  # going out now: kept, its text cleared, and no longer held
    reminder(store, 'r-both', 'sending', body='going out', lease_until=T0 + 30, due=T0 - 5)
    reminder(store, 'r-held-only', 'scheduled', body='held only', due=T0 + 60)
    lapsed_and_held(store)
    for user in ('404', FRIEND):
        depend(store, 'fri_reminder_dependencies', 'r-both', user)
    depend(store, 'fri_reminder_dependencies', 'r-held-only', FRIEND)


def exchange_both_lapsed(store, client):
    """One exchange draws on the writer's lapsed summary and on the friend's, which has lapsed too; an expired claimed
    reminder depends on the friend, with others around it so that the receipt's slot decides what shows (Sol round 3, 1)."""
    lapsed_friend(store)
    many(store, ('INSERT INTO fri_member_summary_generations VALUES (?,?,0)', GUILD, USER),
         ('UPDATE fri_member_summaries SET refreshed=? WHERE user_id=?', T0 - 31 * DAY, USER),
         ("UPDATE chat_turns SET summary_generation=0, summary_dependencies=? WHERE input='what did sam mean'",
          json.dumps([{'user_id': FRIEND, 'generation': 0}])))
    for n in range(4):
        reminder(store, f'r-live-{n}', 'scheduled', body=f'live {n}', due=T0 + 60 + n)
    reminder(store, 'r-late', 'claimed', body='remind me about sam', lease_until=T0 - 1, due=T0 - 10)
    reminder(store, 'r-after', 'sent', body='sent after', due=T0 - 5, lease_until=T0 - 5, expires=T0 + 100)
    depend(store, 'fri_reminder_dependencies', 'r-late', FRIEND)


def draft_own_held_expired(store, client):  # its only link is the writer's own summary, which is held and has expired
    work(store, 'w-own', 'own summary draft', updated=T0 - 20)
    many(store, ('UPDATE fri_member_summaries SET refreshed=? WHERE user_id=?', T0 - 31 * DAY, USER),
         ('INSERT INTO fri_member_summary_generations VALUES (?,?,0)', GUILD, USER),
         ('INSERT INTO fri_own_summary_writes VALUES (?,?,?,?)', 'fri_work_dependencies', 'w-own', GUILD, USER))
    hold(store, USER)


def pending_stale_held(store, client):
    """The turn that asked drew on a held summary, and its provenance has moved: trunk deletes it with the other stale
    exchanges before it looks for the turn that asked, so the question stands (Sol round 3's pending witness)."""
    pending_held(store, client)
    many(store, ('INSERT INTO chat_revisions VALUES (?,1)', FRIEND),
         ("UPDATE chat_pending SET body=json_set(body,'$.provenance',json('[]'))",))


LATE_AT = T0 + 60  # B lapses between the two reads


def lapse_between_reads(store, client):
    """Two external summaries on one exchange. A has lapsed at T0, B lapses at T0 + 50; a claimed reminder with an expired
    lease depends on B (Sol round 3, 3). Read at T0 and at LATE_AT."""
    from fri.state.fri_member_summary import TTL
    lapsed_friend(store)
    many(store, ('INSERT INTO fri_member_summary_generations VALUES (?,?,0)', GUILD, '404'),
         ('INSERT INTO fri_member_summaries VALUES (?,?,?,0,?,?,?,?)', GUILD, '404', 'later', '[]', '[]', T0 - TTL + 50, T0 - 100),
         ("UPDATE chat_turns SET summary_dependencies=? WHERE input='what did sam mean'",
          json.dumps([{'user_id': FRIEND, 'generation': 0}, {'user_id': '404', 'generation': 0}])))
    reminder(store, 'r-b', 'claimed', body='remind me about b', lease_until=T0 + 30, due=T0 - 5)
    depend(store, 'fri_reminder_dependencies', 'r-b', '404')


# --- the cases ------------------------------------------------------------------------------------------------------

def cases():
    """name -> (builder, conversation, flag sets, mention). Flag sets: every one of 16 for the plain worlds, ALL for the
    rest."""
    every, one = FLAGS, [ALL]
    return {
        'public': (nothing, CONVERSATION, every), 'dm': (nothing, DM, every),
        'turn_boundary': (turn_boundary, CONVERSATION, one), 'research_boundary': (research_boundary, CONVERSATION, one),
        'note_boundary': (note_boundary, CONVERSATION, one), 'friend_moved': (friend_moved, CONVERSATION, one),
        'friend_memory_off': (friend_memory_off, CONVERSATION, one), 'member_memory_off': (member_memory_off, CONVERSATION, one),
        'summary_lapsed': (summary_boundary(-1), CONVERSATION, one), 'summary_on_the_line': (summary_boundary(0), CONVERSATION, one),
        'summary_fresh': (summary_boundary(1), CONVERSATION, one), 'summary_privacy_moved': (summary_privacy_moved, CONVERSATION, one),
        'summary_provenance_moved': (summary_provenance_moved, CONVERSATION, one),
        'summary_held': (summary_held, CONVERSATION, one), 'summary_held_and_expired': (summary_held_and_expired, CONVERSATION, one),
        'pending_expired': (pending_boundary(-1), CONVERSATION, one), 'pending_on_the_line': (pending_boundary(0), CONVERSATION, one),
        'pending_friend_moved': (pending_friend_moved, CONVERSATION, one), 'pending_after_lapse': (pending_after_lapse, CONVERSATION, one),
        'pending_held': (pending_held, CONVERSATION, one), 'pending_after_erasure': (pending_after_erasure, CONVERSATION, one),
        'spend_guard': (spend, CONVERSATION, one), 'plans': (plans, CONVERSATION, one),
        'reminders': (reminders, DM, one), 'reminder_lapsed_dependency': (reminder_lapsed_dependency, DM, one),
        'reminder_held_dependency': (reminder_held_dependency, DM, one), 'workspace': (workspace, CONVERSATION, one),
        'workspace_dm': (workspace, DM, one),
        'reminder_claimed_lapsed': (claimed_lapsed, DM, one), 'reminder_ties': (reminder_ties, DM, one),
        'reminder_tie_five': (reminder_tie_five, DM, one), 'ties': (ties, CONVERSATION, one),
        'reminder_late_live': (late_reminder(T0 + DAY), DM, every), 'reminder_late_expired': (late_reminder(T0 - 1), DM, one),
        'draft_held_and_lapsed': (draft_held_and_lapsed, CONVERSATION, one),
        'reminder_held_and_lapsed': (reminder_held_and_lapsed, DM, one),
        'exchange_both_lapsed': (exchange_both_lapsed, DM, [ALL, FLAGS[0]]),
        'draft_own_held_expired': (draft_own_held_expired, CONVERSATION, [FLAGS[0]]),
        'pending_stale_held': (pending_stale_held, CONVERSATION, one),
    }


def build(root: Path, name, builder, conversation, frozen):
    """The case's store, in a folder of its own, and the controller that serves it."""
    reset_ids()
    folder = Path(tempfile.mkdtemp(dir=root))
    controller, client, store = make(folder)
    seed(store, client, conversation)
    builder(store, client)
    return folder, controller, client, store


def scope(conversation, **flags):
    return {'conversation_id': conversation, **flags}


def mention_case(root):
    """A valid mention invitation for the member, with an expired research receipt and a note past its time."""
    reset_ids()
    folder = Path(tempfile.mkdtemp(dir=root))
    controller, client, store = make(folder)
    controller.app.state.agent.update({'enabled': True}, 0, '9')
    seed(store, client)
    event = src(5)
    admitted = client.post('/chat/mentions/admit', headers={'Authorization': 'Bearer ' + FRI}, json={
        'guild_id': GUILD, 'user_id': USER, 'channel_id': CHANNEL, 'conversation_id': CONVERSATION, 'source': event,
        'content': '<@99> hi', 'bot_id': '99'}).json()
    many(store, ('UPDATE web_research SET created=?', T0 - DAY - 1))
    return folder, controller, client, store, {'source': event, 'mention_grant': admitted['mention_grant']}


def expired_mention(root):
    folder, controller, client, store, request = mention_case(root)
    sql(store, 'UPDATE mention_grants SET expires=?', T0 - 1)
    return folder, controller, client, store, request


def route(client, **request):
    """What the route answered. A saved reply's answer key is a random blob the database makes (`randomblob`), so it's one
    fixed word here; whether a reply has one, and where, is still in the bytes."""
    from state_world import raw
    answer = raw(client, **request)
    return {'status': answer.status_code, 'text': ANSWER_KEY.sub('turn:KEY', answer.text)}


def record(only=None):
    """Every response, each on a store built fresh: the old handler wrote as it read, so a second read of the same store
    wouldn't be the first's."""
    out = {}
    root = Path(tempfile.mkdtemp())
    try:
        with Frozen() as frozen:
            for name, (builder, conversation, flag_sets) in cases().items():
                if only and name not in only:
                    continue
                for flags in flag_sets:
                    _, _, client, _ = build(root, name, builder, conversation, None)
                    out.setdefault(name, {})[flag_key(flags)] = route(client, **scope(conversation, **flags))
            if not only or 'lapse_between' in only:
                _, _, client, _ = build(root, 'lapse_between', lapse_between_reads, DM, None)
                first = route(client, **scope(DM, **FLAGS[0]))
                frozen.clock.now = LATE_AT
                out['lapse_between'] = {'t1': first, 't2': route(client, **scope(DM, **ALL))}
                frozen.clock.now = T0
            if not only or 'flagless_twice' in only:
                _, _, client, _ = build(root, 'flagless_twice', exchange_both_lapsed, DM, None)
                request = scope(DM, **FLAGS[0])
                out['flagless_twice'] = {'t1': route(client, **request), 't2': route(client, **request)}
            for name, factory in (() if only else (('mention', mention_case), ('mention_expired', expired_mention))):
                _, _, client, _, request = factory(root)
                out[name] = {flag_key({}): route(client, **request)}
    finally:
        shutil.rmtree(root, ignore_errors=True)
    if only:  # added to what is there: the rest was recorded before and stays as it was
        out = {**json.loads(GOLDEN.read_text()), **out}
    GOLDEN.write_text(json.dumps(out, indent=1, sort_keys=True) + '\n')
    print(f'recorded {sum(len(v) for v in out.values())} responses for {len(out)} cases')


if __name__ == '__main__':
    record(sys.argv[1:] or None)
