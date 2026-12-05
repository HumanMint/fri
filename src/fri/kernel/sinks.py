"""The three sinks (I-1, D-004): the only holders of the provider clients, the Discord write
methods and the writable DB handle. Each checks its argument, then the read set under
`epochs.admission`, then hands off to the transport installed at startup."""

from __future__ import annotations

from typing import Any, Callable

from . import epochs
from .evidence import Authorized, Mutation, ReadSet
from .requests import ProviderRequest

_dispatch_transport = _discord_transport = _writer = None

# Called as hook(mutation, receipt) after each commit; the withdrawal simulation appends here.
on_commit: list[Callable[[Mutation, Any], None]] = []


def install(*, dispatch_transport, discord_transport, writer) -> None:
    """Called once at startup. `writer(mutation, in_transaction)` must call `in_transaction()`
    inside its transaction before it writes."""
    global _dispatch_transport, _discord_transport, _writer
    if _writer is not None:
        raise RuntimeError("sinks are already installed")
    _dispatch_transport, _discord_transport, _writer = (
        dispatch_transport,
        discord_transport,
        writer,
    )


def check_before_dispatch(read_set: ReadSet) -> None:
    epochs.validate(read_set)


def check_before_send(read_set: ReadSet) -> None:
    epochs.validate(read_set)


def check_in_commit(read_set: ReadSet) -> None:
    epochs.validate(read_set)


def _installed(transport):
    if transport is None:
        raise RuntimeError("sinks are not installed")
    return transport


async def dispatch(request: ProviderRequest):
    if not isinstance(request, ProviderRequest):
        raise TypeError("dispatch takes a ProviderRequest")
    transport = _installed(_dispatch_transport)
    async with epochs.admission:
        check_before_dispatch(request.read_set)
        return await transport(request)


async def send(effect: Authorized):
    if not isinstance(effect, Authorized):
        raise TypeError("send takes an Authorized effect")
    transport = _installed(_discord_transport)
    async with epochs.admission:
        check_before_send(effect.read_set)
        return await transport(effect)


async def commit(mutation: Mutation):
    if not isinstance(mutation, Mutation):
        raise TypeError("commit takes a Mutation")
    writer = _installed(_writer)
    async with epochs.admission:
        receipt = await writer(mutation, lambda: check_in_commit(mutation.read_set))
    for hook in on_commit:
        hook(mutation, receipt)
    return receipt
