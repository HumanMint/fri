"""Offline recent-control row keys and exact materialization; no sink is wired here."""

import hashlib
import json
from contextlib import nullcontext
from dataclasses import dataclass

from ..kernel.audience import Audience
from ..kernel.epochs import Stale
from ..kernel.evidence import Readable, SourceRef
from ..kernel.ids import ConversationId
from .control_store import Controls, correction_selection
from .fri_channel_withdrawal import turn_withdrawn
from .gene_controls import grounded

_INVALID = object()


def receipt_digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(',', ':')).encode()).hexdigest()


def source_ids(payload):
    source = payload.get('source') or {}
    continuation = payload.get('continuation') or {}
    ids = [source.get('id'), payload.get('continuation_id'), (continuation.get('source') or {}).get('id')]
    ids += [(item.get('source') or {}).get('id') for item in continuation.get('burst') or ()]
    burst = payload.get('burst_origin') or {}
    ids.append((burst.get('source') or {}).get('id'))
    return tuple(sorted({str(i) for i in ids if i and str(i).isdigit()}))


def source_binding(payload):
    continuation = payload.get('continuation') or {}
    sources = [payload.get('source'), continuation.get('source'),
               (payload.get('burst_origin') or {}).get('source')]
    sources.extend(item.get('source') for item in continuation.get('burst') or ())
    return receipt_digest({'sources': sources, 'continuation_id': payload.get('continuation_id'),
                           'revision': payload.get('revision')})


@dataclass(frozen=True)
class ReceiptKey:
    identifier: str
    user: str
    guild: str
    conversation: str
    target: str
    sources: tuple[str, ...]
    binding: str
    emitted: str
    audience: Audience


@dataclass(frozen=True)
class EligibilityKey:
    user: str
    guild: str
    conversation: str
    selected: str | None
    consumed: bool
    channel: str
    audience: Audience
    play: ReceiptKey | None = None
    invalid_play: bool = False


@dataclass(frozen=True)
class RecentEvidence:
    receipts: tuple[Readable, ...]
    receipt_keys: tuple[ReceiptKey, ...]
    correctable: Readable
    eligibility_key: EligibilityKey


def key_for(row, receipt, body, audience, *, display=True):
    payload = json.loads(row['payload'])
    return ReceiptKey(row['id'], body.user_id, body.guild_id, body.conversation_id,
                      receipt['channel_id'], source_ids(payload), source_binding(payload),
                      receipt_digest(receipt) if display else '', audience)


def selection(controls, body, audience, target_allowed):
    """Capture identities in the same worker as the selected projections."""
    with controls.store.connection() as db:
        db.execute('BEGIN')
        rows = controls.recent_rows(body.user_id, body.guild_id, body.conversation_id, db)
        selected, consumed = correction_selection(db, body.user_id, body.guild_id, body.conversation_id)
        play = db.execute('SELECT * FROM gene_controls WHERE id=?', (selected,)).fetchone() if selected else None
        if selected and not play:
            raise Stale(frozenset({SourceRef('member', body.user_id)}))
        play_key = key_for(play, controls.receipt(play), body, audience, display=False) if play else None
        keyed, initial = [], []
        for row, receipt in rows:
            if not target_allowed(receipt['channel_id']):
                continue
            display = grounded([receipt])[0]
            probe = key_for(row, display, body, audience, display=False)
            valid = materialize(controls.store, probe, lambda _: True, check_content=False,
                                report_invalid=True, db=db)
            key = key_for(row, display, body, audience) if valid is not _INVALID and valid is not None else probe
            keyed.append((display, key))
            initial.append(valid)
        keys = [*(key for _, key in keyed), *([play_key] if play_key else [])]
        if play_key:
            initial.append(materialize(controls.store, play_key, lambda _: True, check_content=False,
                                       report_invalid=True, db=db))
    for key, expected in zip(keys, initial):
        current = materialize(controls.store, key, lambda _: True, check_content=bool(key.emitted),
                              report_invalid=True)
        if expected is None or current is None or (expected is _INVALID) != (current is _INVALID):
            raise Stale(frozenset({SourceRef('member', body.user_id)}))
    with controls.store.connection() as db:
        current_selection = correction_selection(db, body.user_id, body.guild_id, body.conversation_id)
    if current_selection != (selected, consumed):
        raise Stale(frozenset({SourceRef('member', body.user_id)}))
    invalid_play = bool(play_key and initial[-1] is _INVALID)
    keyed = [pair for pair, result in zip(keyed, initial) if result is not _INVALID]
    return keyed, EligibilityKey(body.user_id, body.guild_id, body.conversation_id, selected, consumed,
                                body.channel_id, audience, play_key, invalid_play)


def materialize(store, key, target_allowed, *, check_content=True, report_invalid=False, db=None):
    """Reread one selected row by ID, not the selection window; refuse held sources."""
    controls = Controls(store)
    with (store.connection() if db is None else nullcontext(db)) as db:
        row = db.execute('SELECT * FROM gene_controls WHERE id=? AND user_id=?', (key.identifier, key.user)).fetchone()
        if not row:
            return None
        payload = json.loads(row['payload'])
        if (payload.get('guild_id') != key.guild or payload.get('conversation_id') != key.conversation
                or payload.get('target_channel_id') != key.target or source_ids(payload) != key.sources
                or source_binding(payload) != key.binding
                or not target_allowed(key.target)):
            return None
        receipt = grounded([controls.receipt(row)])[0]
        if check_content and receipt_digest(receipt) != key.emitted:
            return None
        if (store.taken_back(db, key.guild, key.user, key.sources)
                or store.deleted_anywhere(db, key.guild, key.sources)
                or store.withdrawn_during(db, key.guild, key.sources, 0)
                or turn_withdrawn(db, key.guild, key.conversation, payload.get('source'))
                or ('revision' in payload and store._privacy_state(db, key.user)[0] != payload['revision'])):
            return _INVALID if report_invalid else None
    return receipt


def recheck_recent_controls(store, receipt_keys, eligibility_key, target_allowed, audience_of, scope_allowed,
                            held_messages=(), held_channels=()):
    """D-028's isolated row check. The future sink must wait for pending and sample the counter first.

    The caller supplies the durable queues' held IDs after that bounded wait, checks the counter again
    around this worker read, and performs the existing final gate; this function installs none of them.
    """
    conversation = ConversationId(eligibility_key.conversation)
    if not scope_allowed(eligibility_key.guild, eligibility_key.channel):
        raise Stale(frozenset({SourceRef('channel', eligibility_key.channel)}))
    if not conversation.private and audience_of(conversation.channel_id) != eligibility_key.audience:
        raise Stale(frozenset({SourceRef('channel', conversation.channel_id)}))
    held_messages, held_channels = set(held_messages), set(held_channels)
    if str(conversation.channel_id) in held_channels:
        raise Stale(frozenset({SourceRef('channel', conversation.channel_id)}))
    keys = (*receipt_keys, *((eligibility_key.play,) if eligibility_key.play else ()))
    for key in keys:
        is_play = key is eligibility_key.play
        origin = key.conversation.partition(':')[2]
        current = materialize(store, key, (lambda _: True) if is_play else target_allowed,
                              check_content=not is_play, report_invalid=True)
        if ((key.user, key.guild, key.conversation, key.audience) !=
                (eligibility_key.user, eligibility_key.guild, eligibility_key.conversation, eligibility_key.audience)
                or held_messages.intersection(key.sources) or origin in held_channels
                or (not is_play and key.target in held_channels)
                or current is None or (current is _INVALID) != (is_play and eligibility_key.invalid_play)):
            raise Stale(frozenset({SourceRef('member', key.user)}))
    with store.connection() as db:
        selected, consumed = correction_selection(db, eligibility_key.user, eligibility_key.guild,
                                                   eligibility_key.conversation)
    if (selected, consumed) != (eligibility_key.selected, eligibility_key.consumed):
        raise Stale(frozenset({SourceRef('member', eligibility_key.user)}))
