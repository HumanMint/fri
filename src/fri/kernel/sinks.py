"""The three sinks (I-1, D-004): the only holders of the provider clients, the Discord write
methods and the writable DB handle. Each checks its argument and its read set, then hands off to
the transport installed at startup.

No lock is held across a transport: a withdrawal moves its epochs synchronously before its first
await, so the check and the hand-off (no `await` between them) see it. Transports are called as
`transport(argument, recheck)`; one that waits internally (rate-limit bucket, auth refresh,
retry) must call `recheck` again immediately before its final write, and it raises `Stale` if a
source has moved since. `dispatch`'s is `recheck()`. `send`'s is `recheck(destination)`: the
transport computes `destination` (an `Audience`) from the live Discord target it is about to
write to, and `Refused` is raised unless it equals the audience the effect was granted for.

A `writer` is called as `writer(mutation, in_transaction)` and must call `in_transaction()`
inside its transaction before it writes. It checks that the mutation's evidence may reach its
audience, then reads live epochs on the loop (hopping there from the writer thread, with a
timeout, and raising `Stale` or `CheckTimeout` so the transaction rolls back). The single writer
orders any withdrawal's transaction after this one."""

from __future__ import annotations

import asyncio
import threading
from typing import Any, Callable

from . import epochs, policy
from .audience import Audience
from .epochs import Stale
from .evidence import Authorized, Mutation, Readable, ReadSet
from .requests import ProviderRequest

# Seconds the writer thread waits for the loop's epoch read before it aborts the transaction.
COMMIT_CHECK_TIMEOUT = 5.0

_transport: dict[str, Any] = {"dispatch": None, "send": None, "commit": None}

# Called as hook(mutation, receipt) after each commit; the withdrawal simulation appends here.
on_commit: list[Callable[[Mutation, Any], None]] = []


class CheckTimeout(Stale):
    """The loop did not answer the writer thread's epoch read in time."""


def install(*, dispatch_transport=None, discord_transport=None, writer=None) -> None:
    """Called at startup; installs only what is given. A sink can be installed once."""
    given = {"dispatch": dispatch_transport, "send": discord_transport, "commit": writer}
    given = {name: t for name, t in given.items() if t is not None}
    if any(_transport[name] is not None for name in given):
        raise RuntimeError("sink is already installed")
    _transport.update(given)


def check_dispatch_audience(request: ProviderRequest) -> None:
    policy.check_reach(request.read_set, request.audience)


def check_before_dispatch(read_set: ReadSet) -> None:
    epochs.validate(read_set)


def check_audience(effect: Authorized) -> None:
    policy.check_reach(effect.read_set, effect.audience)


def check_destination(effect: Authorized, destination: Audience) -> None:
    if destination != effect.audience:
        raise policy.Refused("the live target is not the audience this effect was granted for")


def check_before_send(read_set: ReadSet) -> None:
    epochs.validate(read_set)


def check_commit_audience(mutation: Mutation) -> None:
    policy.check_reach(mutation.read_set, mutation.audience)


def check_in_commit(read_set: ReadSet) -> None:
    epochs.validate(read_set)


def _installed(name: str):
    if _transport[name] is None:
        raise RuntimeError(f"{name} sink is not installed")
    return _transport[name]


async def dispatch(request: ProviderRequest) -> Readable:
    """The output comes back as evidence carrying the request's sources, read set and audience."""
    if not isinstance(request, ProviderRequest):
        raise TypeError("dispatch takes a ProviderRequest")
    transport = _installed("dispatch")
    check_dispatch_audience(request)
    check_before_dispatch(request.read_set)
    output = await transport(request, lambda: check_before_dispatch(request.read_set))
    return Readable(output, request.read_set.refs, request.audience, request.read_set)


async def send(effect: Authorized):
    if not isinstance(effect, Authorized):
        raise TypeError("send takes an Authorized effect")
    transport = _installed("send")
    check_audience(effect)
    check_before_send(effect.read_set)

    def recheck(destination: Audience) -> None:
        check_destination(effect, destination)
        check_before_send(effect.read_set)

    return await transport(effect, recheck)


async def commit(mutation: Mutation):
    if not isinstance(mutation, Mutation):
        raise TypeError("commit takes a Mutation")
    writer = _installed("commit")
    loop, loop_thread = asyncio.get_running_loop(), threading.get_ident()
    checked = False

    async def on_loop() -> None:
        check_in_commit(mutation.read_set)

    def in_transaction() -> None:
        nonlocal checked
        check_commit_audience(mutation)
        if threading.get_ident() == loop_thread:
            check_in_commit(mutation.read_set)
        else:  # the writer thread: epochs are read on the loop only; re-raises Stale here
            future = asyncio.run_coroutine_threadsafe(on_loop(), loop)
            try:
                future.result(timeout=COMMIT_CHECK_TIMEOUT)
            except TimeoutError:
                future.cancel()
                raise CheckTimeout(mutation.read_set.refs) from None
        checked = True

    receipt = await writer(mutation, in_transaction)
    if not checked:
        raise RuntimeError("the writer returned without running in_transaction()")
    for hook in on_commit:
        hook(mutation, receipt)
    return receipt
