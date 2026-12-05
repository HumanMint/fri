"""The policy decision (I-1): who may cause what, where. Model output is a payload, never the actor."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from typing import Any, Mapping

from .audience import Audience
from .evidence import Authorized, ReadSet
from .ids import UserId

# Actions that need the member's explicit confirmation of the exact payload; filled in as actions
# are added.
NEEDS_CONFIRMATION: frozenset[str] = frozenset()


class Refused(Exception):
    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


@dataclass(frozen=True)
class Permissions:
    fri: frozenset[str]
    asker: frozenset[str]


@dataclass(frozen=True)
class Confirmation:
    member: UserId
    payload_digest: str


def _canonical(value: Any) -> str:
    def plain(o: Any) -> Any:  # frozen payloads: mappingproxy and frozenset
        if isinstance(o, Mapping):
            return dict(o)
        if isinstance(o, (set, frozenset)):
            return sorted(o, key=repr)
        raise TypeError(f"not canonical JSON: {type(o).__name__}")

    return json.dumps(
        value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=plain
    )


def effect_id(turn_id: str, name: str, args: Mapping[str, Any]) -> str:
    """Stable per turn, tool and arguments, so a retry of the same effect has the same ID."""
    raw = f"{turn_id}\0{name}\0{_canonical(args)}"
    return hashlib.sha256(raw.encode()).hexdigest()[:16]


def payload_digest(payload: Mapping[str, Any]) -> str:
    """What a member's confirmation is bound to."""
    return hashlib.sha256(_canonical(payload).encode()).hexdigest()


def check_reach(read_set: ReadSet, audience: Audience) -> None:
    """Every audience the read set carries must allow `audience`; an empty read set passes."""
    if not all(a.allows(audience) for a in read_set.audiences):
        raise Refused("the evidence may not reach that audience")


def authorize(
    actor: str,
    action: str,
    audience: Audience,
    payload: Mapping[str, Any],
    read_set: ReadSet,
    *,
    offered: frozenset[str],
    effect_id: str,
    handles: tuple = (),
    required: frozenset[str] = frozenset(),
    permissions: Permissions | None = None,
    confirmation: Confirmation | None = None,
) -> Authorized:
    """Refuse (raise `Refused`) an action not offered this turn; one built from a `Readable` whose
    audience does not allow `audience`; one whose required permissions Fri or the asker lacks; or
    one needing the actor's confirmation of this payload."""
    if action not in offered:
        raise Refused(f"{action} was not offered this turn")
    check_reach(read_set, audience)
    if required:
        if permissions is None:
            raise Refused("permissions are required and none were given")
        if not required <= permissions.fri:
            raise Refused("fri lacks a required permission")
        if not required <= permissions.asker:
            raise Refused("the asker lacks a required permission")
    if action in NEEDS_CONFIRMATION and not (
        confirmation is not None
        and confirmation.member == actor
        and confirmation.payload_digest == payload_digest(payload)
    ):
        raise Refused(f"{action} needs the actor's confirmation of this payload")
    return Authorized(actor, action, audience, payload, read_set, effect_id, handles)
