"""Deeply immutable evidence and effect types (I-1): tuples, frozensets and mappingproxies only.

Provenance is by type: what leaves carries the read set of the `Readable`s it was built from.
These rules catch mistakes, not deliberate laundering by our own code, such as copying `.value`
into `derive` with an unrelated parent or into a listed `Fixed` site, or a `.map`/`map_n`
callback that reads evidence it was not given. Also out of reach: private-name imports,
`object.__setattr__` on evidence types, closures over other evidence, dynamic imports and renamed
kernel types. Python has no taint tracking; the listed sites and their review are the backstop."""

from __future__ import annotations

import enum
import re
import uuid
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, Callable, Iterable, Mapping

from .audience import Audience
from .ids import MessageId, UserId, _Id

if TYPE_CHECKING:
    from .epochs import Fence

SOURCE_KINDS = frozenset(
    {
        "message",
        "turn",
        "saved_answer",
        "note",
        "summary_generation",
        "channel",
        "member",
        "synthetic",
    }
)


@dataclass(frozen=True)
class SourceRef:
    kind: str
    id: str

    def __post_init__(self) -> None:
        if self.kind not in SOURCE_KINDS:
            raise ValueError(f"unknown source kind {self.kind!r}")


@dataclass(frozen=True)
class ReadSet:
    """What a turn has read: the `(SourceRef, epoch)` pairs, and the audience of each `Readable`."""

    pairs: frozenset[tuple[SourceRef, int]] = frozenset()
    audiences: frozenset[Audience] = frozenset()

    def __post_init__(self) -> None:
        object.__setattr__(self, "pairs", frozenset(self.pairs))
        object.__setattr__(self, "audiences", frozenset(self.audiences))

    def __or__(self, other: ReadSet) -> ReadSet:
        return ReadSet(self.pairs | other.pairs, self.audiences | other.audiences)

    @classmethod
    def of(cls, readables: Iterable[Readable]) -> ReadSet:
        merged = cls()
        for readable in readables:
            merged |= readable.read_set
        return merged

    @property
    def refs(self) -> frozenset[SourceRef]:
        return frozenset(ref for ref, _ in self.pairs)


_SCALARS = (str, bytes, int, float, bool, type(None))
_KEY = re.compile(r"[a-z][a-z0-9_]{0,39}")


def _scalar(value: Any) -> bool:
    """Exact types only: a str or int subclass can carry mutable state."""
    return type(value) in _SCALARS or isinstance(value, _Id)


# what a plain Enum member's own __dict__ holds; anything more is state added to the member
_ENUM_OWN = {"_value_", "_name_", "__objclass__", "_sort_order_"}


def _enum(value: Any) -> bool:
    """A plain Enum member (no int or str mixin) with a scalar value and no added attributes."""
    return (
        isinstance(value, enum.Enum)
        and not isinstance(value, (int, str, bytes, float))
        and _scalar(value.value)
        and set(vars(value)) <= _ENUM_OWN
    )


def freeze(value: Any) -> Any:
    """Deeply immutable copy. Leaves: str, bytes (a bytearray becomes bytes), int, float, bool and
    None of exactly those types, IDs, and enums with a scalar value. Anything else is refused
    rather than kept mutable. Mapping keys are exact `str` or IDs."""
    if isinstance(value, Mapping):
        if not all(type(k) is str or isinstance(k, _Id) for k in value):
            raise TypeError("mapping keys must be str")
        return MappingProxyType({k: freeze(v) for k, v in value.items()})
    if isinstance(value, (list, tuple)):
        return tuple(freeze(v) for v in value)
    if isinstance(value, (set, frozenset)):
        return frozenset(freeze(v) for v in value)
    if isinstance(value, bytearray):
        return bytes(value)
    if _scalar(value) or _enum(value):
        return value
    raise TypeError(f"cannot freeze {type(value).__name__}")


@dataclass(frozen=True)
class Readable:
    """Evidence with its provenance. Nothing about it is secret-by-type; the sinks are the guarantee."""

    value: Any
    sources: frozenset[SourceRef]
    audience: Audience
    read_set: ReadSet

    def __post_init__(self) -> None:
        object.__setattr__(self, "value", freeze(self.value))
        object.__setattr__(self, "sources", frozenset(self.sources))
        if not self.sources <= self.read_set.refs:
            raise ValueError("a source is missing from the read set, so a withdrawal would miss it")
        # Its own audience, not its sources' lineage: a SHARED note keeps SHARED.
        own = ReadSet(audiences=frozenset({self.audience}))
        object.__setattr__(self, "read_set", self.read_set | own)

    def map(self, fn: Callable[[Any], Any]) -> Readable:
        """A new value from this one alone (parse a field, filter, truncate): same sources, read
        set and audience, so a parent cannot be forgotten."""
        return Readable(fn(self.value), self.sources, self.audience, self.read_set)


def from_message(value: Any, message_id: MessageId, audience: Audience, fence: Fence) -> Readable:
    """The one constructor for evidence read from Discord rather than the store. Call it on the
    loop thread, with a fence taken before the fetch started (`fenced_fetch`, `fenced_scan` and
    `from_cache` in `fenced.py` do this; no one else calls it): a message fence must be for this
    message, a scan fence for the audience's channel. It raises `FenceMoved` if that
    counter moved while the fetch was in flight; the caller retries the fetch, not the turn, at
    most twice, and after that the evidence is absent. The read set holds only the message's
    `(ref, epoch)`: the fence is never carried, so an unrelated edit after the scan touches
    nothing. A read from the gateway cache takes its fence at wrap time. Known limit: a fetch
    that starts after the edit event and still gets old content can't be detected locally."""
    from . import epochs  # epochs imports this module

    ref = SourceRef("message", message_id)
    if isinstance(fence.key, SourceRef):
        if fence.key != ref:
            raise ValueError("the fence is for another message")
    elif audience.conversation is None or fence.key[1] != str(audience.conversation.channel_id):
        raise ValueError("the scan fence is for another channel")
    epochs.check_fence(fence)
    return Readable(value, {ref}, audience, ReadSet({(ref, epochs.current(ref))}))


def synthetic(value: Any, audience: Audience) -> Readable:
    """Evidence for evals and tests, always identifiable: a fresh `synthetic` source per call.
    Epoch stores must read an unknown `synthetic` ref as 0."""
    ref = SourceRef("synthetic", uuid.uuid4().hex)
    return Readable(value, {ref}, audience, ReadSet({(ref, 0)}))


@dataclass(frozen=True)
class Fixed:
    """Persona and tool text: not member-derived, carries no read set."""

    text: str | bytes

    def __post_init__(self) -> None:
        if type(self.text) not in (str, bytes):
            raise TypeError("Fixed holds text or bytes")


def _combine(fn: Callable[..., Any], parts: tuple) -> Readable | Fixed:
    readables = [p for p in parts if isinstance(p, Readable)]
    values = []
    for p in parts:
        if isinstance(p, Readable):
            values.append(p.value)
        elif isinstance(p, Fixed):
            values.append(p.text)
        elif _scalar(p) and not isinstance(p, (str, bytes)) or _enum(p) or isinstance(p, _Id):
            values.append(p)
        else:
            raise TypeError(f"cannot combine a {type(p).__name__}")
    value = fn(*values)
    if not readables:
        return Fixed(value)
    sources = frozenset().union(*(r.sources for r in readables))
    return Readable(value, sources, readables[0].audience, ReadSet.of(readables))


def map_n(fn: Callable[..., Any], *parts: Fixed | Readable | _Id | enum.Enum | int | float | None):
    """`fn` of the plain values of `parts` (a `Readable`'s value, a `Fixed`'s text, a scalar
    itself), in order: never a `Readable`. At least one part is a `Readable`; the result carries
    the union of their sources and read sets, and its own audience is the first one's (every
    other audience is in its read set, so a reach check covers them all)."""
    if not any(isinstance(p, Readable) for p in parts):
        raise ValueError("map_n needs at least one Readable")
    return _combine(fn, parts)


def _text(value: Any) -> str | bytes:
    if isinstance(value, enum.Enum):
        value = value.value
    if not isinstance(value, (str, bytes, int, float, type(None))):
        raise TypeError(f"cannot join a {type(value).__name__}")
    return value if isinstance(value, (str, bytes)) else str(value)


def _concat(*values: Any) -> str | bytes:
    pieces = [_text(v) for v in values]
    if any(isinstance(p, bytes) for p in pieces):
        if not all(isinstance(p, bytes) for p in pieces):
            raise TypeError("cannot join bytes with text")
        return b"".join(pieces)
    return "".join(pieces)


def join(*parts: Fixed | Readable | _Id | enum.Enum | int | float | None) -> Readable | Fixed:
    """Pieces into one leaf: all text or all bytes. With no `Readable` it is `Fixed`."""
    return _combine(_concat, parts)


def seal(payload: Mapping[str, Any]) -> tuple[Mapping[str, Any], ReadSet]:
    """Freeze a payload once and collect its provenance. Every leaf must be a `Readable` (stored
    as its value, its read set merged), a `Fixed` (stored as its text), an ID, a number, a bool,
    None or an enum with a scalar value; a plain str or bytes is refused, so member text can't
    arrive without its provenance. A mapping key outside a `Readable` is a short identifier
    (`[a-z][a-z0-9_]{0,39}`) or an ID, so a key can't carry text: a dynamic key is a value, in a
    list of pairs. A transport reads the keys it knows and never serializes a payload mapping
    whole; keys inside a `Readable`'s value are covered by that `Readable`."""
    read_set = ReadSet()

    def walk(value: Any) -> Any:
        nonlocal read_set
        if isinstance(value, Readable):
            read_set |= value.read_set
            return value.value
        if isinstance(value, Fixed):
            return value.text
        if (
            isinstance(value, _Id)
            or _enum(value)
            or (_scalar(value) and not isinstance(value, (str, bytes)))
        ):
            return value
        if isinstance(value, Mapping):
            for k in value:
                if not (isinstance(k, _Id) or (type(k) is str and _KEY.fullmatch(k))):
                    raise TypeError("payload keys are short identifiers or IDs")
            return MappingProxyType({k: walk(v) for k, v in value.items()})
        if isinstance(value, (list, tuple)):
            return tuple(walk(v) for v in value)
        if isinstance(value, (set, frozenset)):
            return frozenset(walk(v) for v in value)
        raise TypeError(f"payload leaf of type {type(value).__name__} has no provenance")

    if not isinstance(payload, Mapping):
        raise TypeError("a payload is a mapping")
    return walk(payload), read_set


@dataclass(frozen=True)
class Authorized:
    """An effect bound to its actor, audience, payload and provenance. Made only by `authorize()`.

    The data that leaves (content, embeds as dicts, file names and sizes, components as dicts) is
    the payload. `handles` holds live objects the transport needs (a `discord.Message` or
    `Interaction` target, a `discord.ui.View`) and only the target and behavior: callbacks and
    component IDs. Every string a member can read (content, embed text, button labels, select
    options, file names) is rendered from the payload; the kernel never freezes or inspects
    handles."""

    actor: UserId
    action: str
    audience: Audience
    payload: Mapping[str, Any]
    read_set: ReadSet
    effect_id: str
    handles: tuple = field(default=(), compare=False, hash=False)
    stamp: bytes = field(default=b"", compare=False, hash=False, repr=False)  # see policy.verify

    def __post_init__(self) -> None:
        object.__setattr__(self, "payload", freeze(self.payload))
        object.__setattr__(self, "handles", tuple(self.handles))


@dataclass(frozen=True)
class Mutation:
    """A write bound for `audience`. The read set is still the caller's: payload leaf typing (as
    for `authorize`) lands with the writer bodies in M2."""

    kind: str
    audience: Audience
    payload: Mapping[str, Any] = field(default_factory=dict)
    read_set: ReadSet = ReadSet()

    def __post_init__(self) -> None:
        object.__setattr__(self, "payload", freeze(self.payload))
