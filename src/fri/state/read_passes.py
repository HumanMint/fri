"""The writes a stored read used to make as it read (A-3b, D-024, D-028), as passes of their own.

`context_read` filters instead, so what it returns doesn't depend on whether this ran, and a pass never changes it.
This only keeps the disk from growing. It runs once when the controller starts and then every `INTERVAL` seconds,
through the kernel's `store_maintenance` entry point (`embed.Controller`), which moves the store-change counter before and after it.
Each step is its own transaction (the summaries' drops, a batch of them each), and each one is the statement the read ran, moved here:

- retention: the chat read's deletes (web research and requests, saved exchanges past a week, the withdrawal tables);
- the notes' retention and the notes whose provenance revision moved;
- the member summaries that lapsed, which drops each (and retires the replies and work that drew on it);
- the saved exchanges whose provenance revision moved (after the summaries: a retired reply's pending question goes with
  its exchange, which must still be there);
- pending questions past their TTL or gone stale;
- the open loops' prune: reminders, plans and drafts past their time;
- the spend-guard audit row of this month and the last that reached the limit without one, for cost rows another path
  wrote and for a month missed at a rollover.
"""

INTERVAL = 600  # seconds. A pass moves the store-change counter, which makes a read in flight retry, so no shorter than the
# 10 minutes the design allows: the read filters, so only disk use waits on it, and everything it removes is days old.
BATCH = 10  # lapsed summaries dropped in one transaction: each drop retires the replies, drafts and reminders that drew on it
PAUSE = 0.05  # seconds the timer leaves between two batches, so a read that waited for one starts before the next


def run_batch(store, name):
    """One transaction of one step. True when the step stopped at its bound and has more to do."""
    with store.connection() as db:
        db.execute('BEGIN IMMEDIATE')
        return bool(STEPS[name](db, store))


def run_passes(store):
    """Every step, in `context_read.ORDER`, a batch at a time (the timer runs the same batches, each through the kernel's
    entry point, so no write lock and no read wait lasts longer than one)."""
    from .context_read import ORDER
    for name in ORDER:
        while run_batch(store, name):
            pass


def _retention(db, store):
    store._prune_chat(db)


def _notes(db, store):
    store._prune_personal(db)


def _exchanges(db, store):
    rows = [dict(row) for row in db.execute("SELECT id,provenance FROM chat_turns WHERE provenance IS NOT NULL "
                                            "AND provenance<>'[]'")]
    store._current_turns(db, rows)


def _summaries(db, store):
    """Drop every lapsed summary (the pinned `lapsed`, which retires what drew on it). Before that, the two transitions of a
    reminder whose order depends on where trunk found the lapse (`context_read.reminder_state`): those it found before the
    loops are cancelled now, and the prune settles an abandoned claim now, so the drop cancels only what the loops'
    own discovery would have, after the prune."""
    from .context_read import Lapses, cancel_early, clock
    from .fri_member_summary import lapsed
    from .fri_social_store import Social
    cancel_early(db, Lapses(db), clock())
    Social.prune(db)
    dropped = 0
    for guild, user in db.execute('SELECT guild_id,user_id FROM fri_member_summaries').fetchall():
        if lapsed(db, guild, user):
            dropped += 1
            if dropped == BATCH:
                return True  # a batch's worth: the next transaction takes the rest


def _pending(db, store):
    from .fri_pending import read as read_pending
    for row in db.execute('SELECT guild_id,conversation_id,user_id,revision FROM chat_pending').fetchall():
        read_pending(db, *row)


def _loops(db, store):
    from .fri_social_store import Social
    from .fri_workspace_store import Workspace
    Social.prune(db)
    Workspace.prune(db)


def _spend(db, store):
    store._record_spend_guard(db)


# One function per transition the old read made, in `context_read.ORDER`'s order: the read's parts present the state as if
# each had run before the ones after it, so a pass between two reads changes rows and nothing they say.
STEPS = {'retention': _retention, 'notes': _notes, 'summaries': _summaries, 'exchanges': _exchanges, 'pending': _pending,
         'loops': _loops, 'spend': _spend}
