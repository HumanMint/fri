"""Offline exact history-topic evidence. No live consumer uses this module."""

import hashlib
import json
from dataclasses import dataclass

from ..kernel.audience import Audience, Kind
from ..kernel.epochs import Stale
from ..kernel.evidence import Readable, SourceRef
from ..kernel.ids import ChannelId, ConversationId
from .fri_channel_withdrawal import withdrawn
from .fri_explore_store import topic_cutoff, topic_projection, topic_rows


@dataclass(frozen=True)
class TopicKey:
    guild: str
    channel: str
    user: str
    source: str
    category: str
    learned_at: float
    revision: int
    enabled: bool
    digest: str


@dataclass(frozen=True)
class HistoryEvidence:
    topics: tuple[Readable, ...]
    keys: tuple[TopicKey, ...]
    guild: str
    user: str
    origin: str
    destination: str
    origin_audience: Audience
    destination_audience: Audience
    destination_parent: str | None
    revision: int
    enabled: bool


def topic_digest(row):
    return hashlib.sha256(json.dumps(topic_projection(row), ensure_ascii=True, separators=(',', ':')).encode()).hexdigest()


def history_topic_key(row, guild, revision, enabled):
    return TopicKey(guild, row['channel_id'], row['user_id'], row['source_id'], row['category'],
                    row['learned_at'], revision, enabled, topic_digest(row))


def materialize_topic(db, store, key, cutoff):
    row = db.execute('SELECT * FROM fri_explore_notes WHERE channel_id=? AND user_id=? AND source_id=? AND category=?',
                     (key.channel, key.user, key.source, key.category)).fetchone()
    if (row is None or row['learned_at'] != key.learned_at or row['learned_at'] < cutoff
            or topic_digest(row) != key.digest or store._privacy_state(db, key.user) != (key.revision, key.enabled)
            or not key.enabled or store.taken_back(db, key.guild, key.user, [key.source])
            or store.deleted_anywhere(db, key.guild, [key.source])
            or store.withdrawn_during(db, key.guild, [key.source], key.learned_at)
            or withdrawn(db, key.guild, [key.channel])):
        return None
    return topic_projection(row)


def select_topics(store, guild, origin, destination, user, include_topics):
    with store.connection() as db:
        db.execute('BEGIN')
        revision, enabled = store._privacy_state(db, user)
        rows = topic_rows(db, origin, user, topic_cutoff()) if include_topics and enabled else ()
        keys = tuple(history_topic_key(row, guild, revision, enabled) for row in rows)
        topics = tuple(topic_projection(row) for row in rows)
    check_rows(store, keys, guild, origin, destination, user, revision, enabled)
    return topics, keys, revision, enabled


def validate_bindings(guild, user, origin, destination, origin_audience, destination_audience, destination_parent,
                      resolve, admitted, withheld, channel_holding, keys):
    refs = frozenset({SourceRef('channel', origin), SourceRef('channel', destination)})
    origin_binding = resolve(ChannelId(origin))
    destination_binding = resolve(ChannelId(destination))
    held = withheld([key.source for key in keys])
    channels_held = channel_holding()
    if (any((key.guild, key.channel, key.user) != (guild, origin, user) for key in keys)
            or not isinstance(origin_audience, Audience) or not isinstance(destination_audience, Audience)
            or origin_audience.kind is not Kind.CHANNEL or destination_audience.kind is not Kind.CHANNEL
            or origin_audience.conversation != ConversationId(f'public:{origin}')
            or destination_audience.conversation != ConversationId(f'public:{destination}')
            or not isinstance(origin_binding, tuple) or len(origin_binding) != 3
            or origin_binding[:2] != (guild, origin_audience)
            or destination_binding != (guild, destination_audience, destination_parent)
            or origin != (destination if destination_parent is None else destination_parent)
            or admitted(guild, origin, user) is not True or admitted(guild, destination, user) is not True
            or not origin_audience.allows(destination_audience)
            or channels_held is not False or not isinstance(held, (set, frozenset)) or bool(held)):
        raise Stale(refs)


def check_rows(store, keys, guild, origin, destination, user, revision, enabled):
    with store.connection() as db:
        db.execute('BEGIN')
        if withdrawn(db, guild, [origin, destination]):
            raise Stale(frozenset({SourceRef('channel', origin), SourceRef('channel', destination)}))
        if store._privacy_state(db, user) != (revision, enabled):
            raise Stale(frozenset({SourceRef('member', user)}))
        cutoff = topic_cutoff()
        for key in keys:
            if materialize_topic(db, store, key, cutoff) is None:
                raise Stale(frozenset({SourceRef('message', key.source), SourceRef('member', key.user)}))
