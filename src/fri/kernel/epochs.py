"""Epochs and withdrawals (I-1). An epoch moves when a source becomes unreadable.

Epochs live on one thread, the event loop's: the first use inside a running loop records it, and
`current`, `validate` and `MemoryEpochs.bump` raise off it. A withdrawal that
arrives on another thread (the controller's sync handlers, Red's `/privacy/erase`) hops to the
loop with `loop.call_soon_threadsafe` or `asyncio.run_coroutine_threadsafe` before it moves
anything. The writer thread's in-transaction check hops to the loop the same way (see `sinks`).
"""

from __future__ import annotations

import asyncio
import threading
from typing import Iterable, Protocol

from .evidence import ReadSet, SourceRef
from .ids import ChannelId


class Stale(Exception):
    def __init__(self, refs: frozenset[SourceRef]):
        super().__init__(f"{len(refs)} source(s) moved")
        self.refs = refs


class EpochSource(Protocol):
    def current(self, ref: SourceRef) -> int:
        """Must never block or take a lock a writer can hold: it runs on the loop while the
        writer thread waits for it inside a transaction."""

    def bump(self, refs: Iterable[SourceRef]) -> None:
        """Move each ref's epoch. Same rules as `current`."""


_thread: int | None = None


def _assert_loop_thread() -> None:
    global _thread
    if _thread is None:  # ownership is established by the first use on a loop
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            raise RuntimeError("epochs: no event-loop thread yet") from None
        _thread = threading.get_ident()
    elif _thread != threading.get_ident():
        raise RuntimeError("epochs: off the event-loop thread")


class MemoryEpochs:
    """In-memory counters: for tests, and for refs the store keeps no counter for."""

    def __init__(self) -> None:
        self._epochs: dict[SourceRef, int] = {}

    def current(self, ref: SourceRef) -> int:
        _assert_loop_thread()
        return self._epochs.get(ref, 0)

    def bump(self, refs: Iterable[SourceRef]) -> None:
        _assert_loop_thread()
        for ref in refs:
            self._epochs[ref] = self.current(ref) + 1


_source: EpochSource = MemoryEpochs()

# Serializes withdrawal entry points with each other. The sinks do not take it: a withdrawal moves
# its epochs synchronously before its first await, so a sink's check sees them without a lock.
admission = asyncio.Lock()


def current(ref: SourceRef) -> int:
    _assert_loop_thread()
    return _source.current(ref)


def validate(read_set: ReadSet) -> None:
    """Raise `Stale` naming every moved ref."""
    _assert_loop_thread()
    moved = frozenset(ref for ref, epoch in read_set.pairs if current(ref) != epoch)
    if moved:
        raise Stale(moved)


async def channel_scope_changed(channel_id: ChannelId) -> None:
    """Who may read a channel narrowed: a permission overwrite, a category move, the default
    role's permissions, an age restriction, or the channel's deletion. It moves the channel's
    epoch, so a read of it in flight yields no `Readable` and one taken earlier goes stale.
    Nothing to persist: it bumps and returns (an `EpochSource` keeps the counter)."""
    if type(channel_id) is not ChannelId:
        raise TypeError("channel_id is a ChannelId")
    _assert_loop_thread()
    _source.bump([SourceRef("channel", channel_id)])
