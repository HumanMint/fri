"""Epochs and withdrawals (I-1). An epoch moves when a source becomes unreadable.

Epochs live on one thread, the event loop's: `install()` (or the first use inside a running loop)
records it, and `current`, `validate` and `MemoryEpochs.bump` raise off it. A withdrawal that
arrives on another thread (the controller's sync handlers, Red's `/privacy/erase`) hops to the
loop with `loop.call_soon_threadsafe` or `asyncio.run_coroutine_threadsafe` before it moves
anything. The writer thread's in-transaction check hops to the loop the same way (see `sinks`).
"""

from __future__ import annotations

import asyncio
import logging
import threading
import time
from dataclasses import dataclass
from typing import Callable, Iterable, Protocol, TypeVar

from .evidence import ReadSet, SourceRef
from .ids import ChannelId, GuildId, MessageId, UserId

LOG = logging.getLogger(__name__)
T = TypeVar("T")


class Stale(Exception):
    def __init__(self, refs: frozenset[SourceRef]):
        super().__init__(f"{len(refs)} source(s) moved")
        self.refs = refs


class FenceMoved(Stale):
    """A fenced counter moved between the fence and the wrap."""


@dataclass(frozen=True)
class Fence:
    """The registry's bump sequence taken before an await; see `from_message`. Never part of a
    read set."""

    seq: int


class EpochSource(Protocol):
    def current(self, ref: SourceRef) -> int:
        """Must never block or take a lock a writer can hold: it runs on the loop while the
        writer thread waits for it inside a transaction."""

    def sequence(self) -> int:
        """A counter that rises by one on every bump, of any ref. Same rules as `current`."""

    def last_bump(self, ref: SourceRef) -> int:
        """The `sequence()` value at the ref's latest bump; 0 if it never moved."""

    def bump(self, refs: Iterable[SourceRef]) -> None:
        """Move each ref's epoch and the sequence by one bump. Same rules as `current`."""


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
        self._seq = 0
        self._last: dict[SourceRef, int] = {}

    def sequence(self) -> int:
        _assert_loop_thread()
        return self._seq

    def last_bump(self, ref: SourceRef) -> int:
        _assert_loop_thread()
        return self._last.get(ref, 0)

    def current(self, ref: SourceRef) -> int:
        _assert_loop_thread()
        return self._epochs.get(ref, 0)

    def bump(self, refs: Iterable[SourceRef]) -> None:
        _assert_loop_thread()
        self._seq += 1
        for ref in refs:
            self._epochs[ref] = self.current(ref) + 1
            self._last[ref] = self._seq


_source: EpochSource = MemoryEpochs()

# The store-change counter (D-017): one per process, memory only, loop thread only. Every withdrawal
# entry point except `pause` moves it first, before anything else, so a store read that took it
# before its await can tell that something was admitted meanwhile. Never a `SourceRef`, never in a
# `ReadSet`; only `fenced_store_read` reads it.
_store_changes = 0


def _store_changed() -> None:
    """Kernel-internal: the first line of each withdrawal entry point's admission."""
    global _store_changes
    _assert_loop_thread()
    _store_changes += 1


def store_changes() -> int:
    """The counter's value, for `fenced_store_read` (a site rule keeps every other caller out)."""
    _assert_loop_thread()
    return _store_changes

# The in-flight count of store maintenance (the pass `store_maintenance` runs), and who waits for it to reach zero. Loop thread
# only, like the counter. It is the maintenance side of the pending count of D-019: a fenced store read never starts while
# it is above zero (see `fenced_store_read`). The withdrawal entry points' own pending count joins it in M2.
_passes = 0
_pass_waiters: list[asyncio.Future] = []


def maintenance_in_flight() -> int:
    """How many maintenance passes are between their start and their end (for `fenced_store_read` and the tests)."""
    _assert_loop_thread()
    return _passes


async def maintenance_idle(timeout: float) -> bool:
    """Wait, at most `timeout` seconds, until no maintenance pass is in flight. True when none is (checked with no await
    between it and the caller's next line, so a pass can't start in between); False on timeout. Cancellation passes through."""
    _assert_loop_thread()
    deadline = time.monotonic() + timeout
    while _passes:
        left = deadline - time.monotonic()
        if left <= 0:
            return False
        waiter = asyncio.get_running_loop().create_future()
        _pass_waiters.append(waiter)
        try:
            await asyncio.wait_for(waiter, left)
        except asyncio.TimeoutError:
            return False
        finally:
            if waiter in _pass_waiters:
                _pass_waiters.remove(waiter)
    return True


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


def fence() -> Fence:
    """Record the bump sequence. Synchronous, on the loop, taken before the await of a fetch or
    a scan. A read from the gateway cache has no await, so its fence is taken at wrap time."""
    _assert_loop_thread()
    return Fence(_source.sequence())


def check_fence(fence: Fence, refs: Iterable[SourceRef]) -> None:
    """Raise `FenceMoved` naming each of `refs` that was bumped after the fence was taken. Only
    the wrapped refs count: an edit to an unrelated message forces no retry."""
    _assert_loop_thread()
    moved = frozenset(ref for ref in refs if _source.last_bump(ref) > fence.seq)
    if moved:
        raise FenceMoved(moved)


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

    Pending count (D-019): an entry point also raises a pending count at admission, beside the
    counter move, and lowers it in a `finally` once its write is persisted. A fenced store read
    never starts while the count is above zero. Nothing that persists a withdrawal may wait on a
    fenced store read, or it deadlocks.
"""


async def withdraw_turn(turn: SourceRef) -> None:
    """A turn is withdrawn (delete or edit of its source message). It moves the message's epoch
    and `conversation_memory` for the conversation the message was in (D-021)."""
    _store_changed()
    raise NotImplementedError("M2")


async def withdraw_saved(answer: SourceRef) -> None:
    """A saved answer is withdrawn, with its ancestry. It moves the answer's epoch, `server_memory`
    and `conversation_memory` for the conversation of the message that caused it (D-017, D-021)."""
    _store_changed()
    raise NotImplementedError("M2")


async def withdraw_channel(channel: ChannelId) -> None:
    """A channel's history is withdrawn. It moves the channel's epoch and `conversation_memory`
    for the conversation(s) of that channel (D-021)."""
    _store_changed()
    raise NotImplementedError("M2")


async def erase_member(user: UserId, cutoff: int) -> None:
    """Forget me: everything from `user` up to `cutoff`.

    It moves the `("member", user)` epoch, so a cached display name and any in-flight read of
    that member's messages go stale (the fenced helpers return no `Readable` for it).

    For M2, with its body: a message created at or before its author's erase cutoff is never
    wrapped, whenever it is fetched. Today `fri_memory.before_erasure` does this in front of the
    reads."""
    _store_changed()
    raise NotImplementedError("M2")


async def channel_scope_changed(channel_id: ChannelId) -> None:
    """Who may read a channel narrowed: a permission overwrite, a category move, the default
    role's permissions, an age restriction, or the channel's deletion. It moves the channel's
    epoch, so a read of it in flight yields no `Readable` and one taken earlier goes stale.
    `withdraw_channel` is a different event: the channel's history is withdrawn.

    Nothing to persist, so unlike the other entries it is real today: it bumps and returns
    (an `EpochSource` keeps the counter)."""
    if type(channel_id) is not ChannelId:
        raise TypeError("channel_id is a ChannelId")
    _store_changed()
    _source.bump([SourceRef("channel", channel_id)])


async def memory_off(user: UserId, scope: str) -> None:
    """A member turns memory off for `scope`. It moves the member's epoch and `server_memory` for
    the guilds it applies to (D-021: every guild that has a counter, if they aren't known in memory
    at admission; it never reads the DB on the loop for this)."""
    _store_changed()
    raise NotImplementedError("M2")


async def remove_note(note: SourceRef) -> None:
    """A note is removed."""
    _store_changed()
    raise NotImplementedError("M2")


async def clear_summary(user: UserId) -> None:
    """A member's summary is cleared.

    Every drop of a member summary because something was withdrawn (a failed recheck, a channel
    withdrawal, the member's own clear) goes through one function that moves `server_memory` and
    the store-change counter; this is the member-facing entry point and calls it. A drop by age
    (expiry, a lapse found at read time) is retention and moves nothing. If the causes can't be
    told apart cheaply, every drop moves `server_memory`, and a drop inside a read makes that read
    retry at most once. The body lands in M2."""
    _store_changed()
    raise NotImplementedError("M2")


async def narrow_consent(user: UserId, scope: str) -> None:
    """Keep here only: a consent narrows to `scope`. It moves the member's epoch and
    `server_memory`, as `memory_off` does (D-021)."""
    _store_changed()
    raise NotImplementedError("M2")


async def pause() -> None:
    """Stop admitting new work while a rollback or restore runs."""
    raise NotImplementedError("M2")


async def withdraw_message(message_id: MessageId) -> None:
    """A raw Discord edit, delete or bulk delete. Moves the message's epoch even when it is
    in no saved turn yet, because an in-flight turn may hold it in its read set. It also moves
    `conversation_memory` for the conversation the message was in, whether or not the store holds
    anything from it (D-021)."""
    _store_changed()
    raise NotImplementedError("M2")


async def clear_member_growth(user: UserId, ref: SourceRef) -> None:
    """Clear what Fri learned about `user` from `ref`."""
    _store_changed()
    raise NotImplementedError("M2")


async def forget_fact(guild: GuildId, fact: str) -> None:
    """The owner removes a server fact (D-017). It moves the guild's `server_memory` epoch."""
    _store_changed()
    raise NotImplementedError("M2")


async def clear_chats(user: UserId) -> None:
    """A member clears their chats (D-017). It moves the member's epoch and every guild's
    `server_memory` epoch."""
    _store_changed()
    raise NotImplementedError("M2")


async def store_maintenance(run: Callable[[], T]) -> T:
    """The store's housekeeping (D-024, D-028): retention, the cleanup of rows whose provenance revision moved, and
    the lapse of expired member summaries. A stored read used to make these writes as it read; it filters now (so its
    bytes don't depend on whether this ran), and this runs them, so the disk doesn't grow.

    Unlike the withdrawal entry points it has a body, and it uses the same mechanism: an in-flight count (D-019's pending
    count, for a pass) and the store-change counter. It raises the count first, then moves the counter, so a read in flight
    retries; a fenced store read that starts after waits until the count is zero (bounded, `fenced.PASS_WAIT`), so no read
    straddles any part of the pass, including the interval after its writes commit and before its worker returns. In
    between, serialized with the entry points under `admission`, it runs `run` (a plain function, which opens its own
    transactions) on a worker thread. After `run` returns, raises or the caller is cancelled, it moves the counter once
    more and lowers the count, each in a `finally`, so the count always comes down. If the caller is cancelled
    meanwhile, `admission` stays held until the worker has exited, a failure of the worker is logged by its type (never its
    text, which could hold member content), and the cancellation propagates. `run` is the caller's: this module never
    imports the store. Returns what `run` returns (a pass in batches says whether it has more to do)."""
    global _passes
    _passes += 1
    try:
        _store_changed()
        try:
            async with admission:
                worker = asyncio.ensure_future(asyncio.to_thread(run))
                try:
                    return await asyncio.shield(worker)
                except asyncio.CancelledError:
                    while not worker.done():  # the pass may still write: keep `admission` until it can't
                        try:
                            await asyncio.wait({worker})
                        except asyncio.CancelledError:
                            pass
                    if not worker.cancelled() and worker.exception() is not None:  # read, so it isn't reported as never retrieved
                        LOG.warning("store maintenance failed during a cancellation: %s", type(worker.exception()).__name__)
                    raise
        finally:
            _store_changed()
    finally:
        _passes -= 1
        if not _passes:
            for waiter in _pass_waiters:
                if not waiter.done():
                    waiter.set_result(None)


for _entry in (
    withdraw_turn, withdraw_saved, withdraw_channel, erase_member, channel_scope_changed,
    memory_off, remove_note, clear_summary, narrow_consent, pause, withdraw_message,
    clear_member_growth, forget_fact, clear_chats,
):  # fmt: skip
    _entry.__doc__ += _ENTRY_RULES


def derived_ids(withdrawal: object) -> frozenset[SourceRef]:
    """Every ref `withdrawal` makes unreadable: the message, its saved answers and their
    ancestry, notes and summary generations learned from it. The simulation's source of truth."""
    raise NotImplementedError("M2")
