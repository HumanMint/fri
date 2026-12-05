"""Discord reads, fenced (I-1): the kernel takes the fence before the await, so a caller can't
pass a late one. Only E-4a's `discord_transport.py` calls these (an AST rule lists it)."""

from __future__ import annotations

from typing import Awaitable, Callable, Iterable

from . import epochs
from .audience import Audience
from .epochs import FenceMoved
from .evidence import Readable, SourceRef, from_message
from .ids import ChannelId, MessageId

RETRIES = 2  # after the first try: the fetch is repeated, never the turn


async def fenced_fetch(
    message_id: MessageId, audience: Audience, fetch: Callable[[], Awaitable]
) -> Readable | None:
    """Fence the message, await `fetch()`, wrap the result. If the message moved meanwhile the
    fetch is repeated, at most `RETRIES` times; then the evidence is absent (`None`)."""
    ref = SourceRef("message", message_id)
    for _ in range(1 + RETRIES):
        fence = epochs.fence(ref)
        value = await fetch()
        try:
            return from_message(value, message_id, audience, fence)
        except FenceMoved:
            continue
    return None


async def fenced_scan(
    channel_id: ChannelId,
    audience: Audience,
    scan: Callable[[], Awaitable[Iterable[tuple[MessageId, object]]]],
) -> tuple[Readable, ...] | None:
    """Fence the channel's change counter, await `scan()` (pairs of message ID and value), wrap
    each. Any edit or delete seen in the channel meanwhile repeats the scan, at most `RETRIES`
    times; then the result is absent (`None`). The fence is never carried in a read set."""
    for _ in range(1 + RETRIES):
        fence = epochs.fence_scan(channel_id)
        pairs = tuple(await scan())
        try:
            return tuple(from_message(value, mid, audience, fence) for mid, value in pairs)
        except FenceMoved:
            continue
    return None


def from_cache(value: object, message_id: MessageId, audience: Audience) -> Readable:
    """A gateway-cache read has no await, so its fence is taken at wrap time."""
    return from_message(value, message_id, audience, epochs.fence(SourceRef("message", message_id)))
