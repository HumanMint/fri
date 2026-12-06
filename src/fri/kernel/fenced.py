"""Discord reads, fenced (I-1): the kernel takes the fence before the await, so a caller can't
pass a late one. Only E-4a's `discord_transport.py` calls these (an AST rule lists it).

The fence is the registry's bump sequence. If the message, its author or its channel was bumped
after the fence was taken, the result is refused. Only an edit (a `message` ref) is repeated, at
most `RETRIES` times; a moved `member` or `channel` ref (forget-me, memory-off, a narrowed channel)
returns `None` at once with no retry, so no `Readable` from that author or channel survives the
read. An author unknown before a fetch by ID is covered, and an unrelated edit forces no retry.

`audience` is a zero-argument callable that reads live state (E's `audience_of(channel)`). Each
attempt calls it right after taking the fence, with no await between them: a restriction that lands
before the fence is seen by the callable, one that lands after it is seen by the fence, and a
retry asks again, so it never reuses an audience computed before the move."""

from __future__ import annotations

from typing import Awaitable, Callable, Iterable, Sequence, TypeVar

from . import epochs
from .audience import Audience
from .epochs import FenceMoved, Stale
from .evidence import Readable, ReadSet, SourceRef, from_message
from .ids import ChannelId, MessageId, UserId

RETRIES = 2  # after the first try: the fetch is repeated, never the turn
PASS_WAIT = 2.0  # seconds a store read waits, before each try, for a maintenance batch in flight to end: the longest batch measured was 70 ms (a backlog), a steady one under 40
T = TypeVar("T")


def _only_edits(refs) -> bool:
    return all(ref.kind == "message" for ref in refs)


async def fenced_fetch(
    message_id: MessageId,
    channel_id: ChannelId,
    audience: Callable[[], Audience],
    fetch: Callable[[], Awaitable[tuple[object, UserId]]],
) -> Readable | None:
    """Fence, await `fetch()` (the value and its author), wrap the result. If one of the three
    sources moved meanwhile: a message (an edit) repeats the fetch, at most `RETRIES` times, then
    the evidence is absent (`None`); a member or channel is absent at once."""
    for _ in range(1 + RETRIES):
        fence = epochs.fence()
        wrap_audience = audience()  # right after the fence: no await between
        value, author_id = await fetch()
        try:
            return from_message(value, message_id, author_id, channel_id, wrap_audience, fence)
        except FenceMoved as moved:
            if _only_edits(moved.refs):
                continue
            return None
    return None


async def fenced_scan(
    channel_id: ChannelId,
    audience: Callable[[], Audience],
    scan: Callable[[], Awaitable[Iterable[tuple[MessageId, UserId, object]]]],
) -> tuple[Readable, ...] | None:
    """Fence, await `scan()` (triples of message ID, author and value), wrap each. A bump to the
    scanned message meanwhile repeats the scan, at most `RETRIES` times, then the result is absent
    (`None`); a bump to the channel or to any scanned author makes it absent at once, even when
    an edit is also named (all moved refs are collected before deciding). The fence is
    never carried in a read set."""
    for _ in range(1 + RETRIES):
        fence = epochs.fence()
        wrap_audience = audience()  # right after the fence: no await between
        triples = tuple(await scan())
        wrapped, moved = [], set()
        try:  # the channel counts even when the scan returned no rows
            epochs.check_fence(fence, [SourceRef("channel", channel_id)])
        except FenceMoved as e:
            moved |= e.refs
        for mid, author, value in triples:  # every moved ref, so an edit can't hide a forget-me
            try:
                wrapped.append(from_message(value, mid, author, channel_id, wrap_audience, fence))
            except FenceMoved as e:
                moved |= e.refs
        if not moved:
            return tuple(wrapped)
        if not _only_edits(moved):
            return None
    return None


def from_cache(
    value: object,
    message_id: MessageId,
    author_id: UserId,
    channel_id: ChannelId,
    audience: Callable[[], Audience],
) -> Readable:
    """A gateway-cache read has no await, so its fence is taken at wrap time, and `audience` is
    called after it."""
    fence = epochs.fence()
    return from_message(value, message_id, author_id, channel_id, audience(), fence)


async def fenced_store_read(
    read: Callable[[], Awaitable[T]],
    describe: Callable[[T], Sequence[tuple[object, Iterable[SourceRef], Audience]]],
) -> tuple[T, tuple[Readable, ...]]:
    """A store read, fenced (D-017). Takes the store-change counter synchronously on the loop,
    awaits `read()`, and if any withdrawal entry point was admitted meanwhile repeats the read (not
    the turn), at most `RETRIES` times, then raises `Stale`. The counter is compared before
    `describe` runs, so a discarded attempt is never described and the terminal `Stale` is empty
    (no describe ran, so there are no refs to name); a `Stale` that `describe` itself raises (a
    selection that moved, say) names its own refs. Otherwise wraps each
    `(value, sources, audience)` that `describe(result)`, which runs synchronously on the loop,
    returns as a `Readable` at the epochs current at wrap time, with no await between the check and
    the wrap. If the counter didn't move, those are the epochs a before-read record would have
    given. Returns the raw result and the `Readable`s in `describe`'s order. `describe` raising
    propagates and wraps nothing.

    Pending count (D-019): before taking the counter, before every try, it waits (at most `PASS_WAIT`
    seconds) until no store maintenance pass is in flight (`epochs.maintenance_in_flight`), and raises
    an empty `Stale` on timeout, so no read overlaps a pass's writes, nor the interval after they commit
    and before the pass returns. A pass that starts while a read is in flight moves the counter, so that
    read retries, and the retry waits. The withdrawal entry points' pending count (M2) joins the same wait,
    so no read starts between a withdrawal's admission and its persistence. Known gap until then: such a
    read isn't prevented. It isn't reachable today, since every entry point but
    `channel_scope_changed` is a stub, and that one persists nothing.

    Over-approximation, accepted: any admission during the read forces a retry, even one for an
    unrelated member or message. The counter is never a source ref and never in a read set."""
    for _ in range(1 + RETRIES):
        if not await epochs.maintenance_idle(PASS_WAIT):
            raise Stale(frozenset())  # fails closed: the caller has no read to wrap
        before = epochs.store_changes()  # no await since the wait: no pass started in between
        result = await read()
        if epochs.store_changes() != before:
            continue  # compared before `describe`: a result that will be retried is never described
        parts = [(v, frozenset(sources), a) for v, sources, a in describe(result)]
        readables = []
        for value, sources, audience in parts:
            if not isinstance(audience, Audience):
                raise TypeError("audience must be an Audience")
            pairs = {(ref, epochs.current(ref)) for ref in sources}
            readables.append(Readable(value, sources, audience, ReadSet(pairs)))
        return result, tuple(readables)
    raise Stale(frozenset())
