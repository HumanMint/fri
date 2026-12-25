"""Which Discord messages each learning report and channel summary read (HumanMint/gene#244), so a message taken back
takes their words with it.

A learning pass reports to the owner: the summary it made and each preference it saved, word for word. Its card repeats
the summary, and the channel summary it saves reaches Fri's context in that channel and the owner's learning tool, as
do an archive search's observations, each with its source's exact words. A message the pass read, withdrawn later
(edited or deleted, by ID or by its exchange's scope), leaves none of that: the report and its card keep a wordless
breadcrumb, pending or delivered, the channel summary goes, and so does an observation from it. So does everything of a
channel withdrawn as a whole (gene #243).

Each report and summary records the messages it read, by ID only, in a table of its own. Triggers clear a record with
its report or summary. One with no record doesn't say what it read, so any message withdrawn by ID takes it. A report's
words and card last a week, delivered or not (gene #250): see expire.
"""
import json
import re

TABLE = ('CREATE TABLE IF NOT EXISTS fri_learning_sources (kind TEXT NOT NULL, item TEXT NOT NULL, '
         'messages TEXT, held INTEGER NOT NULL DEFAULT 0, PRIMARY KEY(kind, item))')
TRIGGERS = {
    'fri_learning_sources_report_gone':
        "AFTER DELETE ON agent_reports BEGIN DELETE FROM fri_learning_sources WHERE kind='report' AND item=OLD.id; END",
    'fri_learning_sources_summary_gone': "AFTER DELETE ON agent_summaries BEGIN DELETE FROM fri_learning_sources "
                                         "WHERE kind='summary' AND item=OLD.channel_id; END",
    # The channel's next summary, from any controller, read what it says, not what this one read.
    'fri_learning_sources_summary_replaced': "AFTER UPDATE ON agent_summaries BEGIN DELETE FROM fri_learning_sources "
                                             "WHERE kind='summary' AND item=OLD.channel_id; END",
    # What v1.1.0 set aside of a report or summary it held back goes with its record, or once it's no longer held.
    'fri_learning_held_gone': 'AFTER DELETE ON fri_learning_sources BEGIN DELETE FROM fri_learning_held '
                              'WHERE kind=OLD.kind AND item=OLD.item; END',
    'fri_learning_held_released': 'AFTER UPDATE OF held ON fri_learning_sources WHEN NOT NEW.held BEGIN DELETE FROM '
                                  'fri_learning_held WHERE kind=NEW.kind AND item=NEW.item; END',
}
# The words v1.1.0 held back, by kind and item as above. Nothing writes them now.
HELD_WORDS = ('CREATE TABLE IF NOT EXISTS fri_learning_held (kind TEXT NOT NULL, item TEXT NOT NULL, kept TEXT NOT NULL, '
              'PRIMARY KEY(kind, item))')
KEPT = 7*86400  # A learning report's week, delivered or not.
CHANNEL = re.compile(r'Channel: <#(\d+)>')
INTERRUPTED = 'Learning pass interrupted.'  # A report the controller wrote itself, with no member's words.
TAKEN = 'Its findings were removed: a message it read was taken back.'
# Also its card's summary, which Fri shows where the conversation summary would be (Sol round 1 of #256, S1).
EXPIRED = 'Its findings expired before they could be delivered.'


def initialize(db):
    db.execute(TABLE)
    db.execute(HELD_WORDS)
    for name, body in TRIGGERS.items():
        db.execute(f'CREATE TRIGGER IF NOT EXISTS {name} {body}')


def record(db, kind, item, messages):
    """What a report (kind 'report', by its ID) or a channel's summary ('summary', by the channel) read."""
    db.execute('INSERT INTO fri_learning_sources VALUES (?,?,?,0) ON CONFLICT(kind, item) DO UPDATE SET '
               'messages=excluded.messages,held=0', (kind, str(item), json.dumps(sorted({str(m) for m in messages}))))


def expire(db, now):
    """Reports past their week (gene #250): a delivered one goes, with its card; one still to be delivered
    keeps only a wordless breadcrumb, its card saying why, pending, so the owner still hears the pass ran (it no longer pauses learning, and goes with the next pass's report, which counts it: see AgentStore.finish). One
    with no words (taken back, or an interrupted pass's) stays as it is. Inside the caller's transaction, or one its
    first statement begins."""
    db.execute('DELETE FROM agent_reports WHERE delivered=1 AND at<?', (now-KEPT,))
    for row in db.execute('SELECT r.id,r.body,c.body AS card FROM agent_reports r LEFT JOIN agent_report_cards c ON '
                          'c.report_id=r.id WHERE r.delivered=0 AND r.at<?', (now-KEPT,)).fetchall():
        if (gone := expired_projection(row)) is None:
            continue
        db.execute('UPDATE agent_reports SET body=? WHERE id=?', (gone[0], row['id']))
        if gone[1]:
            db.execute('UPDATE agent_report_cards SET body=? WHERE report_id=?', (gone[1], row['id']))
        record(db, 'report', row['id'], [])  # Nothing of it is left to take.


def expired_projection(row):
    """(body, card JSON or None) of a report past its week, as expire stores it; None when it has no words left."""
    if row['body'].endswith((TAKEN, EXPIRED)) or row['body'].startswith(INTERRUPTED):
        return None
    card = json.loads(row['card']) if row['card'] else {}
    return (breadcrumb(row['id'], channel_of(row['body'], card), EXPIRED),
            json.dumps({**wordless(card, expired=True), 'summary': EXPIRED}) if card else None)


def channel_of(body, card):
    named = CHANNEL.search(body)
    return str(card.get('channel_id') or (named[1] if named else ''))


def breadcrumb(report, channel, text):
    return f'Learning pass {report[:8]}\n'+(f'Channel: <#{channel}>\n' if channel.isdigit() else '')+text


def wordless(card, **mark):
    """A card without its words, marked as what it is now."""
    return {**card, 'summary': '', 'findings': [], 'term': '', **mark} if card else {}


def found(db, messages=(), channels=()):
    """What these messages, or these whole channels, take: the reports to breadcrumb, the channel summaries to drop,
    and whether an archive observation came from one."""
    messages = {str(message) for message in messages if str(message).isdigit()}
    channels = {str(channel) for channel in channels}

    def read(row):
        return bool(messages) and (row['read'] is None or bool(messages & set(json.loads(row['read']))))
    taken = []
    for row in db.execute("SELECT r.id,r.body,c.body AS card,s.messages AS read "
                          "FROM agent_reports r LEFT JOIN agent_report_cards c ON c.report_id=r.id LEFT JOIN "
                          "fri_learning_sources s ON s.kind='report' AND s.item=r.id").fetchall():
        card = json.loads(row['card']) if row['card'] else {}
        channel = channel_of(row['body'], card)
        if channel in channels or read(row):
            taken.append((row['id'], channel, card))
    dropped = [row['channel_id'] for row in db.execute(
        "SELECT a.channel_id,s.messages AS read FROM agent_summaries a LEFT JOIN fri_learning_sources s ON "
        "s.kind='summary' AND s.item=a.channel_id").fetchall() if row['channel_id'] in channels or read(row)]
    marks = ','.join('?'*len(messages))
    observed = bool((messages or channels) and db.execute(
        f'SELECT 1 FROM fri_explore_notes WHERE source_id IN ({marks}) OR channel_id IN '
        f"({','.join('?'*len(channels))}) LIMIT 1", (*sorted(messages), *sorted(channels))).fetchone())
    return taken, dropped, observed


def naming(db, messages):
    """Whether withdrawing these takes anything (see withdraw): a withdrawal only takes the write lock then."""
    return any(found(db, messages))


def withdraw(db, messages=(), channels=()):
    """Messages, or whole channels, taken back: the learning reports that read them keep only a breadcrumb (no
    summary, disclosures or findings), as do their cards, pending or delivered; the channel summaries that read them
    go, and so do the archive observations made from them. Returns whether anything was taken. Inside the caller's
    write transaction."""
    taken, dropped, observed = found(db, messages, channels)
    for report, channel, card in taken:
        db.execute('UPDATE agent_reports SET body=? WHERE id=?', (breadcrumb(report, channel, TAKEN), report))
        if card:
            db.execute('UPDATE agent_report_cards SET body=? WHERE report_id=?',
                       (json.dumps(wordless(card, withdrawn=True)), report))
        record(db, 'report', report, [])  # Nothing of it is left to take.
    for channel in dropped:
        db.execute('DELETE FROM agent_summaries WHERE channel_id=?', (channel,))
    if observed:
        messages = sorted({str(message) for message in messages if str(message).isdigit()})
        channels = sorted({str(channel) for channel in channels})
        db.execute(f"DELETE FROM fri_explore_notes WHERE source_id IN ({','.join('?'*len(messages))}) OR channel_id "
                   f"IN ({','.join('?'*len(channels))})", (*messages, *channels))
    return bool(taken or dropped or observed)
