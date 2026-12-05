"""The three sinks (I-1, D-004): the only holders of the provider clients, the Discord write
methods and the writable DB handle. Each checks its argument and its read set, then hands off to
the transport installed at startup.

No lock is held across a transport: a withdrawal moves its epochs synchronously before its first
await, so the check and the hand-off (no `await` between them) see it. `dispatch` and `send`
transports are called as `transport(argument, recheck)`; a transport that waits internally
(rate-limit bucket, auth refresh, retry) must call `recheck()` again immediately before its
final write, and `recheck` raises `Stale` if a source has moved since. A `writer` is called as
`writer(mutation, in_transaction)` and must call `in_transaction()` inside its transaction
before it writes."""

from __future__ import annotations

from typing import Any, Callable

from . import epochs
from .evidence import Authorized, Mutation, ReadSet, SourceRef
from .requests import ProviderRequest

_transport: dict[str, Any] = {"dispatch": None, "send": None, "commit": None}

# Called as hook(mutation, receipt) after each commit; the withdrawal simulation appends here.
on_commit: list[Callable[[Mutation, Any], None]] = []


def install(*, dispatch_transport=None, discord_transport=None, writer=None) -> None:
    """Called at startup; installs only what is given. A sink can be installed once."""
    given = {"dispatch": dispatch_transport, "send": discord_transport, "commit": writer}
    given = {name: t for name, t in given.items() if t is not None}
    if any(_transport[name] is not None for name in given):
        raise RuntimeError("sink is already installed")
    _transport.update(given)


def check_before_dispatch(read_set: ReadSet) -> None:
    epochs.validate(read_set)


def check_before_send(read_set: ReadSet) -> None:
    epochs.validate(read_set)


def check_in_commit(read_set: ReadSet, snapshot: dict[SourceRef, int]) -> None:
    """Runs on the writer thread, against the epochs the loop snapshotted at enqueue."""
    epochs.validate(read_set, snapshot)


def _installed(name: str):
    if _transport[name] is None:
        raise RuntimeError(f"{name} sink is not installed")
    return _transport[name]


async def dispatch(request: ProviderRequest):
    if not isinstance(request, ProviderRequest):
        raise TypeError("dispatch takes a ProviderRequest")
    transport = _installed("dispatch")
    check_before_dispatch(request.read_set)
    return await transport(request, lambda: check_before_dispatch(request.read_set))


async def send(effect: Authorized):
    if not isinstance(effect, Authorized):
        raise TypeError("send takes an Authorized effect")
    transport = _installed("send")
    check_before_send(effect.read_set)
    return await transport(effect, lambda: check_before_send(effect.read_set))


async def commit(mutation: Mutation):
    if not isinstance(mutation, Mutation):
        raise TypeError("commit takes a Mutation")
    writer = _installed("commit")
    snapshot = epochs.snapshot(mutation.read_set.refs)
    receipt = await writer(mutation, lambda: check_in_commit(mutation.read_set, snapshot))
    for hook in on_commit:
        hook(mutation, receipt)
    return receipt
