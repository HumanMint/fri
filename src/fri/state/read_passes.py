"""The writes a stored read used to make as it read (A-3b, D-024, D-028), as passes of their own.

`context_read` filters instead, so what it returns doesn't depend on whether this ran, and a pass never changes it.
This only keeps the disk from growing. It runs once when the controller starts and then every `INTERVAL` seconds,
through the kernel's `store_maintenance` entry point (`embed.Controller`), which moves the store-change counter first.
Each step is its own transaction, and each one is the statement the read ran, moved here:

- retention: the chat read's deletes (web research and requests, saved exchanges past a week, the withdrawal tables);
- the notes' retention and the notes whose provenance revision moved;
- the saved exchanges whose provenance revision moved;
- the member summaries that lapsed, which drops each (and retires the replies and work that drew on it);
- pending questions past their TTL or gone stale;
- the open loops' prune: reminders, plans and drafts past their time;
- the month's spend-guard audit row, for cost rows another path wrote.
"""

INTERVAL = 600  # seconds. A pass moves the store-change counter, which makes a read in flight retry, so no shorter than the
# 10 minutes the design allows: the read filters, so only disk use waits on it, and everything it removes is days old.


def run_passes(store):
    from .fri_member_summary import lapsed
    from .fri_pending import read as read_pending
    from .fri_social_store import Social
    from .fri_workspace_store import Workspace

    def retention(db):
        store._prune_chat(db)

    def notes(db):
        store._prune_personal(db)

    def exchanges(db):
        rows = [dict(row) for row in db.execute("SELECT id,provenance FROM chat_turns WHERE provenance IS NOT NULL "
                                                "AND provenance<>'[]'")]
        store._current_turns(db, rows)

    def summaries(db):
        for guild, user in db.execute('SELECT guild_id,user_id FROM fri_member_summaries').fetchall():
            lapsed(db, guild, user)

    def pending(db):
        for row in db.execute('SELECT guild_id,conversation_id,user_id,revision FROM chat_pending').fetchall():
            read_pending(db, *row)

    def loops(db):
        Social.prune(db)
        Workspace.prune(db)

    def spend(db):
        store._record_spend_guard(db)

    for step in (retention, notes, exchanges, summaries, pending, loops, spend):
        with store.connection() as db:
            db.execute('BEGIN IMMEDIATE')
            step(db)
