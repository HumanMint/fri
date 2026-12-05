"""The policy decision (I-1): who may cause what, where. Model output is a payload, never the actor."""

from __future__ import annotations

import dataclasses
import enum
import hashlib
import hmac
import json
import secrets
from dataclasses import dataclass
from typing import Any, Iterable, Mapping

from .audience import Audience
from .evidence import Authorized, Readable, ReadSet, seal
from .ids import UserId

# Per-process and private: only `authorize()` can stamp an effect, and only `verify()` checks one.
_KEY = secrets.token_bytes(32)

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
    def plain(o: Any) -> Any:  # frozen payloads: mappingproxy, frozenset, enums, audiences
        if isinstance(o, Mapping):
            return dict(o)
        if isinstance(o, (set, frozenset)):
            return sorted(o, key=_canonical)  # not repr: that depends on the hash seed
        if isinstance(o, enum.Enum):
            return o.value
        if isinstance(o, bytes):
            return {"$bytes": o.hex()}  # tagged, so it can't collide with a str
        if dataclasses.is_dataclass(o) and not isinstance(o, type):
            return {f.name: getattr(o, f.name) for f in dataclasses.fields(o)}
        raise TypeError(f"not canonical JSON: {type(o).__name__}")

    return json.dumps(
        value, ensure_ascii=True, sort_keys=True, separators=(",", ":"), default=plain
    )


def effect_id(turn_id: str, action: str, args: Mapping[str, Any]) -> str:
    """Stable per turn, action and arguments, so a retry of the same effect has the same ID."""
    return hashlib.sha256(_canonical([turn_id, action, args]).encode()).hexdigest()[:16]


def payload_digest(action: str, audience: Audience, payload: Mapping[str, Any]) -> str:
    """What a member's confirmation is bound to: the action, where it goes and the sealed payload
    (`evidence.seal(payload)[0]`, which is also `Authorized.payload`)."""
    return hashlib.sha256(_canonical([action, audience, payload]).encode()).hexdigest()


def _mac(effect: Authorized) -> bytes:
    fields = [
        effect.actor,
        effect.action,
        effect.audience,
        effect.payload,
        effect.read_set,
        effect.effect_id,
    ]
    return hmac.new(_KEY, _canonical(fields).encode(), hashlib.sha256).digest()


def verify(effect: Authorized) -> None:
    """Refuse (`Refused`) an effect `authorize()` did not stamp, or one changed since: by
    `dataclasses.replace`, `copy`, `object.__setattr__`, or built by hand under any spelling."""
    if not isinstance(effect.stamp, bytes) or not hmac.compare_digest(effect.stamp, _mac(effect)):
        raise Refused("the effect was not made by authorize(), or was changed since")


def check_reach(read_set: ReadSet, audience: Audience) -> None:
    """Every audience the read set carries must allow `audience`; an empty read set passes."""
    if not all(a.allows(audience) for a in read_set.audiences):
        raise Refused("the evidence may not reach that audience")


def derive(value: Any, parents: Iterable[Readable], audience: Audience) -> Readable:
    """Evidence computed from other evidence (a summary, a model output): it carries all of its
    parents' sources and read sets, and must be allowed to reach `audience`."""
    parents = tuple(parents)
    if not parents:
        raise ValueError("derived evidence needs at least one parent")
    read_set = ReadSet.of(parents)
    check_reach(read_set, audience)
    return Readable(value, frozenset().union(*(p.sources for p in parents)), audience, read_set)


def authorize(
    actor: UserId,
    action: str,
    audience: Audience,
    payload: Mapping[str, Any],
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
    one needing the actor's confirmation of this payload. The payload is sealed once (see
    `evidence.seal`): its read set is whatever its `Readable`s carry, and a plain-str leaf is a
    `TypeError`. The digest, the stored payload and the read set all come from that one snapshot."""
    if not isinstance(actor, UserId):
        raise TypeError("actor is a UserId")
    if action not in offered:
        raise Refused(f"{action} was not offered this turn")
    frozen, read_set = seal(payload)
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
        and confirmation.payload_digest == payload_digest(action, audience, frozen)
    ):
        raise Refused(f"{action} needs the actor's confirmation of this payload")
    effect = Authorized(actor, action, audience, frozen, read_set, effect_id, handles)
    object.__setattr__(effect, "stamp", _mac(effect))
    return effect
