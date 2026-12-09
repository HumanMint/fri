"""Discord send sink; checks effects before handing them to the installed transport."""

from __future__ import annotations

from typing import Any

from . import epochs, policy
from .audience import Audience
from .evidence import Authorized, ReadSet

_transport: dict[str, Any] = {"send": None}


def install(*, discord_transport=None) -> None:
    """Called at startup; installs only what is given. A sink can be installed once."""
    given = {"send": discord_transport}
    given = {name: t for name, t in given.items() if t is not None}
    if any(_transport[name] is not None for name in given):
        raise RuntimeError("sink is already installed")
    _transport.update(given)


def check_stamp(effect: Authorized) -> None:
    policy.verify(effect)


def check_audience(effect: Authorized) -> None:
    policy.check_reach(effect.read_set, effect.audience)


def check_destination(effect: Authorized, destination: Audience) -> None:
    if destination != effect.audience:
        raise policy.Refused("the live target is not the audience this effect was granted for")


def check_before_send(read_set: ReadSet) -> None:
    epochs.validate(read_set)


def _installed(name: str):
    if _transport[name] is None:
        raise RuntimeError(f"{name} sink is not installed")
    return _transport[name]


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
