"""Persistent, scoped archive coverage. Plans and historical observations are never authority."""

import datetime as dt
import json
import time


def initialize(db):
    db.executescript('''
        CREATE TABLE IF NOT EXISTS fri_explore_queries (
            key TEXT PRIMARY KEY, channel_id TEXT NOT NULL, user_id TEXT NOT NULL,
            term TEXT NOT NULL, depth INTEGER NOT NULL, before_id TEXT NOT NULL,
            done INTEGER NOT NULL DEFAULT 0, at REAL NOT NULL, passes INTEGER NOT NULL DEFAULT 0);
        CREATE TABLE IF NOT EXISTS fri_explore_seen (
            message_id TEXT PRIMARY KEY, channel_id TEXT NOT NULL, user_id TEXT NOT NULL, at REAL NOT NULL);
        CREATE TABLE IF NOT EXISTS fri_explore_members (
            channel_id TEXT NOT NULL, user_id TEXT NOT NULL, name TEXT NOT NULL, at REAL NOT NULL,
            PRIMARY KEY(channel_id,user_id));
        CREATE TABLE IF NOT EXISTS fri_explore_notes (
            channel_id TEXT NOT NULL, user_id TEXT NOT NULL, source_id TEXT NOT NULL,
            category TEXT NOT NULL, topic TEXT NOT NULL, evidence TEXT NOT NULL,
            source_at REAL NOT NULL, learned_at REAL NOT NULL,
            PRIMARY KEY(channel_id,user_id,source_id,category));
        CREATE TABLE IF NOT EXISTS fri_explore_rotation (
            user_id TEXT PRIMARY KEY, completed_round INTEGER NOT NULL, at REAL NOT NULL);
        INSERT OR IGNORE INTO fri_explore_rotation
            SELECT user_id,1,max(at) FROM fri_explore_seen GROUP BY user_id;
    ''')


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
    cutoff = topic_cutoff()
    db.execute('DELETE FROM fri_explore_notes WHERE learned_at<?', (cutoff,))
    return [topic_projection(row) for row in topic_rows(db, channel, user, cutoff)]


def erase(db, user):
    for table in ('fri_explore_seen', 'fri_explore_members', 'fri_explore_notes', 'fri_explore_rotation'):
        db.execute(f'DELETE FROM {table} WHERE user_id=?', (user,))
    # Search terms/reasons may derive from several members; clear them conservatively.
    db.execute('DELETE FROM fri_explore_queries')
    row = db.execute('SELECT value FROM agent_state WHERE key="learning_claim"').fetchone()
    if row and row[0] != 'null':
        claim = json.loads(row[0])
        if claim.get('mode') == 'explore':
            claim.pop('exploration', None)
            claim.pop('plan', None)
            claim.pop('target', None)
            claim['privacy_invalidated'] = True
            db.execute('UPDATE agent_state SET value=? WHERE key="learning_claim"', (json.dumps(claim),))
