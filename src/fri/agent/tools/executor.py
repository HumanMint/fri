"""What runs around a tool (I-4): the checks before `run`, effect IDs, and bound confirmations."""

from __future__ import annotations

import json
from typing import Any, Iterable, Mapping

from fri.fri_outcomes import Outcome
from fri.fri_outcomes import receipt as tool_receipt
from fri.kernel import policy
from fri.kernel.audience import Audience
from fri.kernel.evidence import Fixed
from fri.kernel.ids import ConversationId, UserId

from .records import ToolCall, ToolResult, unwrapped

UNAVAILABLE = Fixed('That step is unavailable or already ran. No action repeated.')
SHAPE = Fixed('The step has missing or extra arguments.')
VALUE = Fixed('An argument has the wrong type or value.')
NOT_LISTED = Fixed('That channel was not offered.')
NOT_READ = Fixed('That message was not read this turn.')
_TYPES = {'string': str, 'integer': int, 'boolean': bool}


def _of_type(value: Any, kinds: Iterable[str]) -> bool:
    # bool is an int in Python; an integer field never takes one.
    return any(type(value) is _TYPES[kind] for kind in kinds if kind in _TYPES)


def listed_channels(offer: Mapping[str, Any]) -> set[str]:
    """The channel IDs an offer listed (read_recent's rows and its default)."""
    ids = {str(row['channel_id']) for row in offer.get('channels') or ()
           if isinstance(row, Mapping) and row.get('channel_id') is not None}
    return ids | {str(offer['default_channel_id'])} if offer.get('default_channel_id') else ids


class Executor:
    """One per turn. `check` is the guard before a spec's `run`; `record` notes how an effect ended."""

    def __init__(self, turn_id: str):
        self.turn_id = turn_id
        self.outcomes: dict[str, Outcome] = {}  # effect ID -> how it ended, for every call that was let through
        self.seen: set[str] = set()  # Legacy fingerprints of the calls let through: the repeat check's key.

    def effect_id(self, call: ToolCall) -> str:
        # The kernel's hash over the unwrapped values, so a later step's response (another read set) gets the same ID.
        return policy.effect_id(self.turn_id, call.name, {key: unwrapped(value) for key, value in call.args.items()})

    def check(self, call: ToolCall, offered: Mapping[str, Any], read_ids: frozenset[str], spec: Any = None) -> ToolResult | None:
        """A `rejected` result when the call may not run; otherwise the call is claimed and None comes back.
        `spec` is the registered ToolSpec (its `args` schema and ref marks); without one only the name, the
        repeat check and the offer apply."""
        effect = self.effect_id(call)
        if 'kind' in call.args:
            return self._rejected(call, SHAPE, effect)
        # The repeat test is the base's own: ASCII-escaped JSON of the whole action, so two spellings of one string match.
        fingerprint = json.dumps({'kind': call.name, **{key: unwrapped(value) for key, value in call.args.items()}}, sort_keys=True)
        reason = None if call.name in offered and fingerprint not in self.seen else UNAVAILABLE
        reason = reason or (spec is not None and self._arguments(call, spec, offered[call.name], read_ids)) or None
        if reason:
            return self._rejected(call, reason, effect)
        self._authorize(call)
        # Claimed (reads too, as the old fingerprint did): a crash or timeout mid-run leaves it uncertain, never rerun.
        self.seen.add(fingerprint)
        self.outcomes[effect] = Outcome.UNCERTAIN
        return None

    def _authorize(self, call: ToolCall) -> None:
        # shortcut: authorize() takes a ReadSet built from Readables and none exist yet, wire in B-6
        return None

    def record(self, call: ToolCall, result: ToolResult) -> None:
        self.outcomes[result.effect_id or self.effect_id(call)] = result.outcome

    def _arguments(self, call, spec, offer, read_ids) -> Fixed | None:
        fields = spec.args
        if set(call.args) != set(fields):
            return SHAPE
        for name, field in fields.items():
            value = unwrapped(call.args[name])
            kinds = field['type'] if isinstance(field['type'], (list, tuple)) else [field['type']]
            if not _of_type(value, kinds) or ('enum' in field and value not in field['enum']):
                return VALUE
            if field.get('ref') == 'channel' and str(value) not in listed_channels(offer):
                return NOT_LISTED
            if field.get('ref') == 'message' and str(value) not in read_ids:
                return NOT_READ
        return None

    def _rejected(self, call: ToolCall, reason: Fixed, effect: str) -> ToolResult:
        # Not claimed: the repeat check reads `outcomes` for what ran, and a refusal ran nothing.
        return ToolResult(call.call_id, Outcome.REJECTED, tool_receipt(call.name, {'blocked': reason.text}),
                          reason, effect, None, None)


def bind(action: str, audience: Audience, payload: Mapping[str, Any], asker: UserId) -> policy.Confirmation:
    """A prepared payload's confirmation: bound to its digest and to the member asked (I-4 amendment)."""
    # shortcut: digest over the plain payload; the kernel digests the sealed one, wire when B-6 has Readables
    return policy.Confirmation(asker, policy.payload_digest(action, audience, payload))


def confirm(confirmation: policy.Confirmation, clicker: UserId, action: str, audience: Audience,
            payload: Mapping[str, Any]) -> None:
    """Refuse (`policy.Refused`) another member's click or a payload changed since it was prepared."""
    if confirmation.member != clicker:
        raise policy.Refused('only the member asked can confirm')
    if confirmation.payload_digest != policy.payload_digest(action, audience, payload):
        raise policy.Refused('the payload changed since it was prepared')


def turn_audience(public: bool, channel: Any, member: Any) -> Audience:
    """The audience of the turn's place, from its constructors."""
    conversation = ConversationId(f"{'public' if public else 'private'}:{channel}")
    # everyone_can_read stays False: the narrowest reading, only used to bind the digest.
    return Audience.channel(conversation, everyone_can_read=False) if public else Audience.dm(UserId(str(member)), conversation)
