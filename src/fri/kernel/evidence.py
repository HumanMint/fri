"""Deeply immutable evidence and effect types (I-1): tuples, frozensets and mappingproxies only.

Provenance is by type: what leaves carries the read set of the `Readable`s it was built from.
These rules catch mistakes, not deliberate laundering by our own code, such as copying `.value`
into `derive` with an unrelated parent or into a listed `Fixed` site, or a `.map`/`map_n`
callback that reads evidence it was not given. Also out of reach: private-name imports,
`object.__setattr__` on evidence types, closures over other evidence, dynamic imports and renamed
kernel types. Python has no taint tracking; the listed sites and their review are the backstop.

Stated limits, accepted by the council (C-2): a closure over other evidence gives a result
without that parent; bools, `None` and enums are provenance-free (they say which one, never free
text); an ID is any run of digits, so it says which one by convention, not by type; and a
provider library's own rate-limit wait (discord.py's) happens inside its call, where the
transport cannot `recheck`.

Hooks and error callbacks are trusted code, registered at start-up by the kernel, the state layer
or a test. The kernel contains what one raises (`Exception`, `CancelledError`): the write still
counts and `commit` returns its receipt. It does not defend against a hook built to defeat it,
such as one that cancels its own task or whose attributes raise on lookup."""

from __future__ import annotations

import enum
import math
import time
import uuid
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, Callable, Iterable, Mapping

from .audience import Audience
from .ids import ChannelId, MessageId, UserId, ZoneKey, _Id
from .keys import KEY_NAMES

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
        "server_memory",  # this server's stored memory as a whole; id = the guild (D-017)
        # this conversation's stored context as a whole; id = the conversation id the store keys rows by
        # (`public:N`, `private:N`), memory-only (D-021)
        "conversation_memory",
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
        if not all(
            type(k) is str or (isinstance(k, _Id) and not isinstance(k, ZoneKey)) for k in value
        ):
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


def from_message(
    value: Any,
    message_id: MessageId,
    author_id: UserId,
    channel_id: ChannelId,
    audience: Audience,
    fence: Fence,
) -> Readable:
    """The one constructor for evidence read from Discord rather than the store. Call it on the
    loop thread, with a fence taken before the fetch started (`fenced_fetch`, `fenced_scan` and
    `from_cache` in `fenced.py` do this; no one else calls it). It carries three sources, each at
    its epoch: the message, its author (`member`) and its channel (`channel`), so a forget-me or a
    change of the channel's scope while the turn is in flight makes it stale. It raises
    `FenceMoved` if any of the three was bumped after the fence was taken. The fenced helpers retry
    the fetch (not the turn, at most twice) only when every moved ref is a `message` ref (an edit);
    a moved `member` or `channel` gives no evidence at once. The fence is never
    carried in a read set. Known limit: a fetch that starts after the edit event and still gets old
    content can't be detected locally."""
    from . import epochs  # epochs imports this module

    if not isinstance(audience, Audience):
        raise TypeError("audience must be an Audience")
    if not (
        type(message_id) is MessageId
        and type(author_id) is UserId
        and type(channel_id) is ChannelId
    ):
        raise TypeError("message, author and channel IDs are typed")
    if audience.conversation is not None and audience.conversation.channel_id != channel_id:
        raise ValueError("the audience is for another channel")
    refs = (
        SourceRef("message", message_id),
        SourceRef("member", author_id),
        SourceRef("channel", channel_id),
    )
    epochs.check_fence(fence, refs)
    return Readable(value, set(refs), audience, ReadSet({(r, epochs.current(r)) for r in refs}))


def synthetic(value: Any, audience: Audience) -> Readable:
    """Evidence for evals and tests, always identifiable: a fresh `synthetic` source per call.
    Epoch stores must read an unknown `synthetic` ref as 0."""
    ref = SourceRef("synthetic", uuid.uuid4().hex)
    return Readable(value, {ref}, audience, ReadSet({(ref, 0)}))


@dataclass(frozen=True)
class Fixed:
    """Persona and tool text, a clock reading or a constant: not member-derived, carries no read
    set. A number is a `Fixed` or a `Readable`, never bare."""

    text: str | bytes | int | float

    def __post_init__(self) -> None:
        if type(self.text) not in (str, bytes, int, float):
            raise TypeError("Fixed holds text, bytes or a number")


@dataclass(frozen=True)
class Formatted:
    """Text a kernel formatter rendered from an ID or a number (`mention`, `timestamp`): it keeps
    the sources and read set of what it came from, but a transport doesn't count it as member
    text. Built only in the kernel."""

    text: str
    sources: frozenset[SourceRef]
    read_set: ReadSet

    def __post_init__(self) -> None:
        if type(self.text) is not str:
            raise TypeError("Formatted holds text")
        object.__setattr__(self, "sources", frozenset(self.sources))
        if not self.sources <= self.read_set.refs:
            raise ValueError("a source is missing from the read set, so a withdrawal would miss it")


def now() -> Fixed:
    """The clock, as a float timestamp."""
    return Fixed(time.time())


def compute(fn: Callable[..., Any], *parts: Fixed) -> Fixed:
    """`fn` of the plain values of `Fixed` parts only (the clock plus a delay): never evidence."""
    if not all(isinstance(p, Fixed) for p in parts):
        raise TypeError("compute takes Fixed parts only")
    result = fn(*(p.text for p in parts))
    if isinstance(result, bytes):  # bytes in a Fixed are for listed sites only
        raise TypeError("compute returns text or a number")
    return Fixed(result)


def mention(target: UserId | ChannelId | Readable) -> Formatted:
    """`<@id>` or `<#id>`. A `Readable` ID (`r.map(UserId)`) keeps its sources and read set."""
    value = target.value if isinstance(target, Readable) else target
    if isinstance(value, UserId):
        text = f"<@{value}>"
    elif isinstance(value, ChannelId):
        text = f"<#{value}>"
    else:
        raise TypeError("mention takes a user or channel ID")
    if isinstance(target, Readable):
        return Formatted(text, target.sources, target.read_set)
    return Formatted(text, frozenset(), ReadSet())


def zone(key: ZoneKey | Readable) -> Formatted:
    """The zone's name as text. A `Readable` zone key keeps its sources and read set."""
    value = key.value if isinstance(key, Readable) else key
    if not isinstance(value, ZoneKey):
        raise TypeError("zone takes a ZoneKey")
    text = str.__str__(value)  # the validated text, whatever a subclass does to __str__
    if isinstance(key, Readable):
        return Formatted(text, key.sources, key.read_set)
    return Formatted(text, frozenset(), ReadSet())


_STYLES = frozenset("tTdDfFR")  # Discord's timestamp styles


def timestamp(number: Readable | Fixed, style: str) -> Formatted:
    """`<t:N:style>` of a whole number of seconds. A `Readable` number keeps its sources and read
    set, so the timestamp goes stale with them."""
    if type(style) is not str or style not in _STYLES:
        raise ValueError("style is one of t T d D f F R")
    if not isinstance(number, (Readable, Fixed)):
        raise TypeError("timestamp takes a Readable or Fixed number")
    value = number.value if isinstance(number, Readable) else number.text
    if type(value) not in (int, float) or (type(value) is float and not math.isfinite(value)):
        raise TypeError("timestamp takes a finite number")
    text = f"<t:{int(value)}:{style}>"
    if isinstance(number, Readable):
        return Formatted(text, number.sources, number.read_set)
    return Formatted(text, frozenset(), ReadSet())


def _combine(fn: Callable[..., Any], parts: tuple, *, loose: bool) -> Readable | Formatted | Fixed:
    values, carriers, readables = [], [], []
    for p in parts:
        if isinstance(p, Readable):
            readables.append(p)
            carriers.append(p)
            values.append(p.value)
        elif isinstance(p, Formatted):
            carriers.append(p)
            values.append(p.text)
        elif isinstance(p, Fixed):
            values.append(p.text)
        elif _enum(p) or (loose and (p is None or type(p) is bool)):
            values.append(p)
        else:
            raise TypeError(f"cannot combine a {type(p).__name__}")
    value = fn(*values)
    sources = frozenset().union(*(c.sources for c in carriers))
    if readables:
        return Readable(value, sources, readables[0].audience, ReadSet.of(carriers))
    if carriers:
        return Formatted(value, sources, ReadSet.of(carriers))
    return Fixed(value)


def map_n(fn: Callable[..., Any], *parts: Fixed | Formatted | Readable | enum.Enum | bool | None):
    """`fn` of the plain values of `parts` (a `Readable`'s value, a `Fixed`'s or `Formatted`'s
    text, an enum, a bool or None itself), in order: never a `Readable`. At least one part is a
    `Readable`; the result carries the union of their sources and read sets, and its own audience
    is the first Readable's (every other audience is in its read set, so a reach check covers
    them all). A bare number or ID is not a part: a number is a `Readable` or a `Fixed`, an ID
    becomes a `Formatted` through `mention`."""
    if not any(isinstance(p, Readable) for p in parts):
        raise ValueError("map_n needs at least one Readable")
    return _combine(fn, parts, loose=True)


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


def join(*parts: Fixed | Formatted | Readable | enum.Enum) -> Readable | Formatted | Fixed:
    """Pieces into one leaf: all text or all bytes. Any `Readable` part makes it a `Readable`,
    else any `Formatted` part makes it `Formatted`, else it is `Fixed` (the all-Fixed path stays
    in the kernel). Parts are `Readable`, `Formatted`, `Fixed` or enum only."""
    return _combine(_concat, parts, loose=False)


def seal(payload: Mapping[str, Any]) -> tuple[Mapping[str, Any], ReadSet, frozenset[tuple]]:
    """Freeze a payload once; returns it, its read set and the paths of its `Readable` leaves.
    Every leaf must be a `Readable` (stored as its value, its read set merged), a `Formatted`
    (stored as its text, read set merged), a `Fixed` (stored as its text or number), an ID, a
    bool, None or an enum with a scalar value; a plain str, bytes, int or float is refused, so
    member text or a member's number can't arrive without its provenance. A mapping key outside a
    `Readable` is one of `keys.KEY_NAMES`: a dynamic key is a value, in a list of pairs. A path
    is the keys and list indices down to the leaf (`"*"` for a set member), so a transport can
    treat member text differently from its own. A transport reads the keys it knows and never
    serializes a payload mapping whole; keys inside a `Readable`'s value are covered by that
    `Readable`."""
    read_set = ReadSet()
    readable_paths: set[tuple] = set()

    def walk(value: Any, path: tuple) -> Any:
        nonlocal read_set
        if isinstance(value, Readable):
            read_set |= value.read_set
            readable_paths.add(path)
            return value.value
        if isinstance(value, Formatted):
            read_set |= value.read_set
            return value.text
        if isinstance(value, Fixed):
            return value.text
        if isinstance(value, _Id) or _enum(value) or value is None or type(value) is bool:
            return value
        if isinstance(value, Mapping):
            for k in value:
                if not (type(k) is str and k in KEY_NAMES):
                    raise TypeError("payload keys are listed in kernel/keys.py")
            return MappingProxyType({k: walk(v, path + (k,)) for k, v in value.items()})
        if isinstance(value, (list, tuple)):
            return tuple(walk(v, path + (i,)) for i, v in enumerate(value))
        if isinstance(value, (set, frozenset)):
            return frozenset(walk(v, path + ("*",)) for v in value)
        raise TypeError(f"payload leaf of type {type(value).__name__} has no provenance")

    if not isinstance(payload, Mapping):
        raise TypeError("a payload is a mapping")
    return walk(payload, ()), read_set, frozenset(readable_paths)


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
    readable_paths: frozenset[tuple] = frozenset()  # from `seal`: where member text sits
    handles: tuple = field(default=(), compare=False, hash=False)
    stamp: bytes = field(default=b"", compare=False, hash=False, repr=False)  # see policy.verify

    def __post_init__(self) -> None:
        object.__setattr__(self, "payload", freeze(self.payload))
        object.__setattr__(self, "readable_paths", frozenset(self.readable_paths))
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
