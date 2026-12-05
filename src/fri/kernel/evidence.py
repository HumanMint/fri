"""Deeply immutable evidence and effect types (I-1): tuples, frozensets and mappingproxies only.

Provenance is by type: what leaves carries the read set of the `Readable`s it was built from.
These rules catch mistakes, not deliberate laundering by our own code, such as copying `.value`
into `derive` with an unrelated parent or into a listed `Fixed` site. Python has no taint
tracking; the listed sites and their review are the backstop."""

from __future__ import annotations

import enum
import uuid
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Any, Callable, Iterable, Mapping

from .audience import Audience
from .ids import MessageId, _Id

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


def _keys(mapping: Mapping) -> None:
    if not all(isinstance(k, str) for k in mapping):
        raise TypeError("mapping keys must be str")


def freeze(value: Any) -> Any:
    """Deeply immutable copy. Leaves: str, bytes (a bytearray becomes bytes), int, float, bool,
    None, enums. Anything else is refused rather than kept mutable."""
    if isinstance(value, Mapping):
        _keys(value)
        return MappingProxyType({k: freeze(v) for k, v in value.items()})
    if isinstance(value, (list, tuple)):
        return tuple(freeze(v) for v in value)
    if isinstance(value, (set, frozenset)):
        return frozenset(freeze(v) for v in value)
    if isinstance(value, bytearray):
        return bytes(value)
    if isinstance(value, (str, bytes, int, float, type(None), enum.Enum)):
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


def from_message(value: Any, message_id: MessageId, audience: Audience) -> Readable:
    """The one constructor for evidence read from Discord rather than the store. Call it on the
    loop thread: it reads the message's epoch itself, so the caller never supplies one."""
    from . import epochs  # epochs imports this module

    ref = SourceRef("message", message_id)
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
        if not isinstance(self.text, (str, bytes)):
            raise TypeError("Fixed holds text or bytes")


def map_n(fn: Callable[..., Any], *parts: Fixed | Readable | _Id | enum.Enum | int | float | None):
    """`fn` of the plain values of `parts` (a `Readable`'s value, a `Fixed`'s text, a scalar
    itself), in order: never a `Readable`. The result carries the union of the `Readable`s'
    sources and read sets, and its own audience is the first one's (every other audience is in
    its read set, so a reach check covers them all). With no `Readable` it is `Fixed`."""
    readables = [p for p in parts if isinstance(p, Readable)]
    values = []
    for p in parts:
        if isinstance(p, Readable):
            values.append(p.value)
        elif isinstance(p, Fixed):
            values.append(p.text)
        elif isinstance(p, (_Id, enum.Enum, int, float, type(None))):
            values.append(p)
        else:
            raise TypeError(f"cannot map a {type(p).__name__}")
    value = fn(*values)
    if not readables:
        return Fixed(value)
    sources = frozenset().union(*(r.sources for r in readables))
    return Readable(value, sources, readables[0].audience, ReadSet.of(readables))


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
    """Pieces into one leaf: `map_n` with concatenation (all text, or all bytes)."""
    return map_n(_concat, *parts)


def seal(payload: Mapping[str, Any]) -> tuple[Mapping[str, Any], ReadSet]:
    """Freeze a payload once and collect its provenance. Every leaf must be a `Readable` (stored
    as its value, its read set merged), a `Fixed` (stored as its text), an ID, a number, a bool,
    None or an enum; a plain str is refused, so member text can't arrive without its provenance."""
    read_set = ReadSet()

    def walk(value: Any) -> Any:
        nonlocal read_set
        if isinstance(value, Readable):
            read_set |= value.read_set
            return value.value
        if isinstance(value, Fixed):
            return value.text
        if isinstance(value, (_Id, enum.Enum, int, float, type(None))):
            return value
        if isinstance(value, Mapping):
            _keys(value)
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

    actor: str
    action: str
    audience: Audience
    payload: Mapping[str, Any]
    read_set: ReadSet
    effect_id: str
    handles: tuple = field(default=(), compare=False, hash=False)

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
