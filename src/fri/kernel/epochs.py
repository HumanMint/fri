"""Epochs and withdrawals (I-1). An epoch moves when a source becomes unreadable.

Epochs live on one thread, the event loop's: `install()` (or the first use inside a running loop)
records it, and `current`, `validate` and `MemoryEpochs.bump` raise off it. A withdrawal that
arrives on another thread (the controller's sync handlers, Red's `/privacy/erase`) hops to the
loop with `loop.call_soon_threadsafe` or `asyncio.run_coroutine_threadsafe` before it moves
anything. The writer thread's in-transaction check hops to the loop the same way (see `sinks`).
"""

from __future__ import annotations

import asyncio
import threading
from dataclasses import dataclass
from typing import Iterable, Protocol

from .evidence import ReadSet, SourceRef
from .ids import ChannelId, MessageId, UserId


class Stale(Exception):
    def __init__(self, refs: frozenset[SourceRef]):
        super().__init__(f"{len(refs)} source(s) moved")
        self.refs = refs


class FenceMoved(Stale):
    """A fenced counter moved between the fence and the wrap."""


@dataclass(frozen=True)
class Fence:
    """A counter's value taken before an await; see `from_message`. Never part of a read set."""

    key: SourceRef | tuple[str, str]
    counter: int


class EpochSource(Protocol):
    def current(self, ref: SourceRef) -> int:
        """Must never block or take a lock a writer can hold: it runs on the loop while the
        writer thread waits for it inside a transaction."""


_thread: int | None = None


def _assert_loop_thread() -> None:
    global _thread
    if _thread is None:  # ownership is established by install() or the first use on a loop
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

# One in-memory counter per channel, moved by `channel_changed`: what a scan of the channel fences.
# It is not the `channel` SourceRef, which means the channel itself changed (removed or restricted).
_channel_changes: dict[str, int] = {}

# Serializes withdrawal entry points with each other. The sinks do not take it: a withdrawal moves
# its epochs synchronously before its first await, so a sink's check sees them without a lock.
admission = asyncio.Lock()


def install(source: EpochSource) -> None:
    global _source, _thread
    _source = source
    _thread = threading.get_ident()


def current(ref: SourceRef) -> int:
    _assert_loop_thread()
    return _source.current(ref)


def fence(ref: SourceRef) -> Fence:
    """Record a ref's counter. Synchronous, on the loop, taken before the await of a fetch by ID
    (`ref` is the message's `SourceRef("message", id)`). A read from the gateway cache has no
    await, so its fence is taken at wrap time."""
    return Fence(ref, current(ref))


def fence_scan(channel_id: ChannelId) -> Fence:
    """Record a channel's change counter, before the await of a scan (history, search)."""
    _assert_loop_thread()
    return Fence(("scan", str(channel_id)), _channel_changes.get(str(channel_id), 0))


def channel_changed(channel_id: ChannelId) -> None:
    """An edit or delete was seen in the channel. `withdraw_message` (M2) calls it together with
    moving the message's epoch; which updates count as a change is decided there."""
    _assert_loop_thread()
    _channel_changes[str(channel_id)] = _channel_changes.get(str(channel_id), 0) + 1


def check_fence(fence: Fence) -> None:
    """Raise `FenceMoved` if the fenced counter moved since."""
    if isinstance(fence.key, SourceRef):
        now = current(fence.key)
    else:
        _assert_loop_thread()
        now = _channel_changes.get(fence.key[1], 0)
    if now != fence.counter:
        raise FenceMoved(
            frozenset({fence.key}) if isinstance(fence.key, SourceRef) else frozenset()
        )


def validate(read_set: ReadSet) -> None:
    """Raise `Stale` naming every moved ref."""
    _assert_loop_thread()
    moved = frozenset(ref for ref, epoch in read_set.pairs if current(ref) != epoch)
    if moved:
        raise Stale(moved)


_ENTRY_RULES = """

    Rules for every withdrawal entry point (bodies land in M2): the epochs move first,
    synchronously, before the first await, so dispatch of affected work is blocked at once. The
    caller is told "done" only after the withdrawal is persisted; after a crash between the two,
    the existing pending-withdrawal path settles it. Entries serialize with each other under
    `admission`. A caller on another thread hops to the loop first (see the module docstring).
"""


async def withdraw_turn(turn: SourceRef) -> None:
    """A turn is withdrawn (delete or edit of its source message)."""
    raise NotImplementedError("M2")


async def withdraw_saved(answer: SourceRef) -> None:
    """A saved answer is withdrawn, with its ancestry."""
    raise NotImplementedError("M2")


async def withdraw_channel(channel: ChannelId) -> None:
    """A channel's history is withdrawn."""
    raise NotImplementedError("M2")


async def erase_member(user: UserId, cutoff: int) -> None:
    """Forget me: everything from `user` up to `cutoff`."""
    raise NotImplementedError("M2")


async def memory_off(user: UserId, scope: str) -> None:
    """A member turns memory off for `scope`."""
    raise NotImplementedError("M2")


async def remove_note(note: SourceRef) -> None:
    """A note is removed."""
    raise NotImplementedError("M2")


async def clear_summary(user: UserId) -> None:
    """A member's summary is cleared."""
    raise NotImplementedError("M2")


async def narrow_consent(user: UserId, scope: str) -> None:
    """Keep here only: a consent narrows to `scope`."""
    raise NotImplementedError("M2")


async def pause() -> None:
    """Stop admitting new work while a rollback or restore runs."""
    raise NotImplementedError("M2")


async def withdraw_message(message_id: MessageId) -> None:
    """A raw Discord edit, delete or bulk delete. Moves the message's epoch even when it is
    in no saved turn yet, because an in-flight turn may hold it in its read set, and calls
    `channel_changed` for its channel."""
    raise NotImplementedError("M2")


async def clear_member_growth(user: UserId, ref: SourceRef) -> None:
    """Clear what Fri learned about `user` from `ref`."""
    raise NotImplementedError("M2")


for _entry in (
    withdraw_turn, withdraw_saved, withdraw_channel, erase_member, memory_off, remove_note,
    clear_summary, narrow_consent, pause, withdraw_message, clear_member_growth,
):  # fmt: skip
    _entry.__doc__ += _ENTRY_RULES


def derived_ids(withdrawal: object) -> frozenset[SourceRef]:
    """Every ref `withdrawal` makes unreadable: the message, its saved answers and their
    ancestry, notes and summary generations learned from it. The simulation's source of truth."""
    raise NotImplementedError("M2")
