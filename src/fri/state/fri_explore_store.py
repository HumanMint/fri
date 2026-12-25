"""Historical observations an archive search left. They are never authority."""

import datetime as dt
import time


def initialize(db):
    db.executescript('''
        CREATE TABLE IF NOT EXISTS fri_explore_notes (
            channel_id TEXT NOT NULL, user_id TEXT NOT NULL, source_id TEXT NOT NULL,
            category TEXT NOT NULL, topic TEXT NOT NULL, evidence TEXT NOT NULL,
            source_at REAL NOT NULL, learned_at REAL NOT NULL,
            PRIMARY KEY(channel_id,user_id,source_id,category));
    ''')
    # What the archive search kept to know where it was (members' names and search terms) goes for good: no search
    # runs any more. Every start, since an older version makes these again, empty.
    for table in ('queries', 'seen', 'members', 'rotation'):
        db.execute(f'DROP TABLE IF EXISTS fri_explore_{table}')


def topic_projection(row):
    return {**{key: row[key] for key in ('user_id', 'source_id', 'category', 'topic', 'evidence', 'source_at')},
            'source_date': dt.datetime.fromtimestamp(row['source_at'], dt.timezone.utc).date().isoformat()}


def topic_cutoff():
    return time.time()-90*86400


def topic_rows(db, channel, user, cutoff):
    return db.execute(
        'SELECT channel_id,user_id,source_id,category,topic,evidence,source_at,learned_at FROM fri_explore_notes '
        'WHERE channel_id=? AND learned_at>=? '+('AND user_id=? ' if user else '')+'ORDER BY learned_at DESC LIMIT ?',
        (channel, cutoff, user, 8) if user else (channel, cutoff, 20)).fetchall()


def notes(db, channel, user=None):
    return [topic_projection(row) for row in topic_rows(db, channel, user, topic_cutoff())]


def erase(db, user):
    db.execute('DELETE FROM fri_explore_notes WHERE user_id=?', (user,))
