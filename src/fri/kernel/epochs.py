"""Epochs and withdrawals (I-1). An epoch moves when a source becomes unreadable."""

from __future__ import annotations

import asyncio
from typing import Protocol

from .evidence import ReadSet, SourceRef
from .ids import ChannelId, MessageId, UserId


class Stale(Exception):
    def __init__(self, refs: frozenset[SourceRef]):
        super().__init__(f"{len(refs)} source(s) moved")
        self.refs = refs


class EpochSource(Protocol):
    def current(self, ref: SourceRef) -> int: ...


class MemoryEpochs:
    """In-memory counters: for tests, and for refs the store keeps no counter for."""

    def __init__(self) -> None:
        self._epochs: dict[SourceRef, int] = {}

    def current(self, ref: SourceRef) -> int:
        return self._epochs.get(ref, 0)

    def bump(self, refs) -> None:
        for ref in refs:
            self._epochs[ref] = self.current(ref) + 1


_source: EpochSource = MemoryEpochs()

# Shared by the withdrawal entry points and the sinks: the last check and the hand-off
# happen under it, so a pending withdrawal blocks affected work at once (D-004 item 3).
admission = asyncio.Lock()


def install(source: EpochSource) -> None:
    global _source
    _source = source


def current(ref: SourceRef) -> int:
    return _source.current(ref)


def validate(read_set: ReadSet) -> None:
    moved = frozenset(ref for ref, epoch in read_set.pairs if current(ref) != epoch)
    if moved:
        raise Stale(moved)


# Withdrawal entry points. Each is admitted (under `admission`) before it persists. Bodies land in M2.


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
    raise NotImplementedError("M2")


async def clear_summary(user: UserId) -> None:
    raise NotImplementedError("M2")


async def narrow_consent(user: UserId, scope: str) -> None:
    """Keep here only: a consent narrows to `scope`."""
    raise NotImplementedError("M2")


async def pause() -> None:
    """Stop admitting new work while a rollback or restore runs."""
    raise NotImplementedError("M2")


async def withdraw_message(message_id: MessageId) -> None:
    """A raw Discord edit, delete or bulk delete. Moves the message's epoch even when it is
    in no saved turn yet, because an in-flight turn may hold it in its read set."""
    raise NotImplementedError("M2")


def derived_ids(withdrawal: object) -> frozenset[SourceRef]:
    """Every ref `withdrawal` makes unreadable: the message, its saved answers and their
    ancestry, notes and summary generations learned from it. The simulation's source of truth."""
    raise NotImplementedError("M2")
