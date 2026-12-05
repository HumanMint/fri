"""Deeply immutable evidence and effect types (I-1): tuples, frozensets and mappingproxies only."""

from __future__ import annotations

from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Any, Mapping

from .audience import Audience

SOURCE_KINDS = frozenset(
    {"message", "turn", "saved_answer", "note", "summary_generation", "channel", "member"}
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
    """The `(SourceRef, epoch)` pairs a turn has read."""

    pairs: frozenset[tuple[SourceRef, int]] = frozenset()

    def __post_init__(self) -> None:
        object.__setattr__(self, "pairs", frozenset(self.pairs))

    def __or__(self, other: ReadSet) -> ReadSet:
        return ReadSet(self.pairs | other.pairs)

    @property
    def refs(self) -> frozenset[SourceRef]:
        return frozenset(ref for ref, _ in self.pairs)


def freeze(value: Any) -> Any:
    """Recursively turn dicts/lists/sets into mappingproxies/tuples/frozensets."""
    if isinstance(value, Mapping):
        return MappingProxyType({k: freeze(v) for k, v in value.items()})
    if isinstance(value, (list, tuple)):
        return tuple(freeze(v) for v in value)
    if isinstance(value, (set, frozenset)):
        return frozenset(freeze(v) for v in value)
    return value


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


@dataclass(frozen=True)
class Fixed:
    """Persona and tool text: not member-derived, carries no read set."""

    text: str


@dataclass(frozen=True)
class Authorized:
    """An effect bound to its actor, audience, payload and provenance. Made only by `authorize()`.

    The data that leaves (content, embeds as dicts, file names and sizes, components as dicts) is
    the payload; handles carry no member data the payload lacks. `handles` holds live objects the
    transport needs (a `discord.Message`/`Interaction` target, a `discord.ui.View`); the kernel
    never freezes or inspects them."""

    actor: str
    action: str
    audience: Audience
    payload: Mapping[str, Any]
    read_set: ReadSet
    effect_id: str
    handles: tuple = field(default=(), compare=False, hash=False)

    def __post_init__(self) -> None:
        object.__setattr__(self, "payload", freeze(self.payload))


@dataclass(frozen=True)
class Mutation:
    kind: str
    payload: Mapping[str, Any] = field(default_factory=dict)
    read_set: ReadSet = ReadSet()

    def __post_init__(self) -> None:
        object.__setattr__(self, "payload", freeze(self.payload))
