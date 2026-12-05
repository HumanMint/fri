"""Discord reads, fenced (I-1): the kernel takes the fence before the await, so a caller can't
pass a late one. Only E-4a's `discord_transport.py` calls these (an AST rule lists it).

The fence is the registry's bump sequence. A result is refused, and the fetch repeated at most
`RETRIES` times, if the message, its author or its channel was bumped after the fence was taken;
an author unknown before a fetch by ID is covered, and an unrelated edit forces no retry."""

from __future__ import annotations

from typing import Awaitable, Callable, Iterable

from . import epochs
from .audience import Audience
from .epochs import FenceMoved
from .evidence import Readable, from_message
from .ids import ChannelId, MessageId, UserId

RETRIES = 2  # after the first try: the fetch is repeated, never the turn


async def fenced_fetch(
    message_id: MessageId,
    channel_id: ChannelId,
    audience: Audience,
    fetch: Callable[[], Awaitable[tuple[object, UserId]]],
) -> Readable | None:
    """Fence, await `fetch()` (the value and its author), wrap the result. If one of the three
    sources moved meanwhile the fetch is repeated, at most `RETRIES` times; then the evidence is
    absent (`None`)."""
    for _ in range(1 + RETRIES):
        fence = epochs.fence()
        value, author_id = await fetch()
        try:
            return from_message(value, message_id, author_id, channel_id, audience, fence)
        except FenceMoved:
            continue
    return None


async def fenced_scan(
    channel_id: ChannelId,
    audience: Audience,
    scan: Callable[[], Awaitable[Iterable[tuple[MessageId, UserId, object]]]],
) -> tuple[Readable, ...] | None:
    """Fence, await `scan()` (triples of message ID, author and value), wrap each. A bump to the
    channel or to any scanned message or author meanwhile repeats the scan, at most `RETRIES`
    times; then the result is absent (`None`). The fence is never carried in a read set."""
    for _ in range(1 + RETRIES):
        fence = epochs.fence()
        triples = tuple(await scan())
        try:
            return tuple(
                from_message(value, mid, author, channel_id, audience, fence)
                for mid, author, value in triples
            )
        except FenceMoved:
            continue
    return None


def from_cache(
    value: object,
    message_id: MessageId,
    author_id: UserId,
    channel_id: ChannelId,
    audience: Audience,
) -> Readable:
    """A gateway-cache read has no await, so its fence is taken at wrap time."""
    return from_message(value, message_id, author_id, channel_id, audience, epochs.fence())
