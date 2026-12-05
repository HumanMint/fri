"""The three sinks (I-1, D-004): the only holders of the provider clients, the Discord write
methods and the writable DB handle. Each checks its argument and its read set, then hands off to
the transport installed at startup.

`send` first verifies the stamp only `authorize()` makes (an effect changed or built any other way
is refused before any transport), and `dispatch` recomputes the read set from the request's parts
instead of trusting its field.

No lock is held across a transport: a withdrawal moves its epochs synchronously before its first
await, so the check and the hand-off (no `await` between them) see it. Transports are called as
`transport(argument, recheck)`; one that waits internally (rate-limit bucket, auth refresh,
retry) must call `recheck` again immediately before its final write, and it raises `Stale` if a
source has moved since; it also resets the flag the sink reads afterwards, so a transport that
returns without a last `recheck` is a `RuntimeError` on all three sinks. `dispatch`'s is
`recheck()`. `send`'s is `recheck(destination)`: the transport computes `destination` (an `Audience`) from the live Discord target it is about to
write to, and `Refused` is raised unless it equals the audience the effect was granted for.

A `writer` is called as `writer(mutation, in_transaction)` and must call `in_transaction()`
inside its transaction before it writes. It checks that the mutation's evidence may reach its
audience, then reads live epochs on the loop (hopping there from the writer thread, with a
timeout, and raising `Stale` or `CheckTimeout` so the transaction rolls back). The single writer
orders any withdrawal's transaction after this one. The writer and the `on_commit` hooks run as
one task the caller cannot cancel."""

from __future__ import annotations

import asyncio
import logging
import threading
from typing import Any, Callable

from . import epochs, policy
from .audience import Audience
from .epochs import Stale
from .evidence import Authorized, Mutation, Readable, ReadSet
from .requests import Part, ProviderRequest, read_set_of

# Seconds the writer thread waits for the loop's epoch read before it aborts the transaction.
COMMIT_CHECK_TIMEOUT = 5.0

_transport: dict[str, Any] = {"dispatch": None, "send": None, "commit": None}

# Hooks and error callbacks are trusted code, registered at start-up by the kernel, the state layer
# or a test. The kernel contains what one raises (`Exception`, `CancelledError`): the write still
# counts and `commit` returns its receipt. It does not defend against a hook built to defeat it,
# such as one that cancels its own task or whose attributes raise on lookup.
# Called as hook(mutation, receipt) after each commit; the withdrawal simulation appends here.
# A hook that raises never makes the committed write look failed: every hook runs, and each error
# goes to `on_commit_errors` callbacks as (mutation, error), or to the log if there are none.
on_commit: list[Callable[[Mutation, Any], None]] = []
on_commit_errors: list[Callable[[Mutation, BaseException], None]] = []
LOG = logging.getLogger(__name__)


class CheckTimeout(Stale):
    """The loop did not answer the writer thread's epoch read in time."""


def install(*, dispatch_transport=None, discord_transport=None, writer=None) -> None:
    """Called at startup; installs only what is given. A sink can be installed once."""
    given = {"dispatch": dispatch_transport, "send": discord_transport, "commit": writer}
    given = {name: t for name, t in given.items() if t is not None}
    if any(_transport[name] is not None for name in given):
        raise RuntimeError("sink is already installed")
    _transport.update(given)


def check_dispatch_audience(audience: Audience, read_set: ReadSet) -> None:
    policy.check_reach(read_set, audience)


def check_stamp(effect: Authorized) -> None:
    policy.verify(effect)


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


def _hook_name(hook: Callable) -> str:
    """Never raises: a hook's own attribute lookup can."""
    try:
        name = hook.__qualname__
        return name if type(name) is str else "<hook>"
    except (Exception, asyncio.CancelledError):
        return "<hook>"


def _report(mutation: Mutation, hook: Callable, exc: BaseException) -> None:
    """Never raises: the row is already written. The log gets the hook's name and the exception's
    type only: a message or traceback can carry member text from the mutation's payload."""
    callbacks = list(on_commit_errors)
    for callback in callbacks:
        try:
            callback(mutation, exc)
        except (Exception, asyncio.CancelledError) as failure:
            LOG.error(
                "on_commit error callback failed (%s): %s", mutation.kind, type(failure).__name__
            )
    if not callbacks:
        LOG.error(
            "on_commit hook %s failed (%s): %s", _hook_name(hook), mutation.kind, type(exc).__name__
        )


async def dispatch(request: ProviderRequest) -> Readable:
    """The output comes back as evidence carrying the request's sources, read set and audience."""
    if not isinstance(request, ProviderRequest):
        raise TypeError("dispatch takes a ProviderRequest")
    if type(request.audience) is not Audience:
        raise TypeError("audience must be an Audience")
    transport = _installed("dispatch")
    if type(request.parts) is not tuple or not all(type(p) is Part for p in request.parts):
        raise TypeError("parts must be a tuple of Part")
    # recomputed here: the request's own read_set field is never trusted
    read_set = read_set_of(request.parts)
    check_dispatch_audience(request.audience, read_set)
    check_before_dispatch(read_set)
    rechecked = False

    def recheck() -> None:
        nonlocal rechecked
        rechecked = False
        check_before_dispatch(read_set)
        rechecked = True

    output = await transport(request, recheck)
    if not rechecked:
        raise RuntimeError("the transport returned without calling recheck()")
    return Readable(output, read_set.refs, request.audience, read_set)


async def send(effect: Authorized):
    if not isinstance(effect, Authorized):
        raise TypeError("send takes an Authorized effect")
    transport = _installed("send")
    check_stamp(effect)
    check_audience(effect)
    check_before_send(effect.read_set)
    rechecked = False

    def recheck(destination: Audience) -> None:
        nonlocal rechecked
        rechecked = False
        check_destination(effect, destination)
        check_before_send(effect.read_set)
        rechecked = True

    receipt = await transport(effect, recheck)
    if not rechecked:
        raise RuntimeError("the transport returned without calling recheck(destination)")
    return receipt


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
        checked = False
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

    async def run():
        receipt = await writer(mutation, in_transaction)
        if not checked:
            raise RuntimeError("the writer returned without running in_transaction()")
        errors = []
        for hook in list(on_commit):
            try:
                hook(mutation, receipt)
            except (Exception, asyncio.CancelledError) as exc:  # a hook's cancel is its own failure
                errors.append((hook, exc))
        for hook, exc in errors:
            _report(mutation, hook, exc)
        return receipt

    # the writer and its hooks are one task: cancelling the caller can't drop a committed row
    return await asyncio.shield(asyncio.ensure_future(run()))
