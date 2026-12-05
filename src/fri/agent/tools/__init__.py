"""The tool registry (I-4): every tool Fri can offer is registered once, and the schema and offers are read from it."""

import importlib
import re
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from types import MappingProxyType
from typing import Any

from .legacy import OFFER


class Effect(StrEnum):
    READ = 'read'  # No effect anywhere.
    PREPARE = 'prepare'  # A preview; nothing persists until the member confirms on a component.
    WRITE_OWN = 'write_own'  # The speaker's own memory or settings.
    SEND = 'send'  # A Discord write.
    EXTERNAL = 'external'  # A Gene control or another process's effect.


class Verify(StrEnum):
    NONE = 'none'  # Only for a read.
    RECEIPT = 'receipt'  # The sink's or the controller's receipt is the proof.
    REFETCH = 'refetch'  # The tool reads Discord back after acting.


class Scope(StrEnum):
    OWN = 'own'
    CHANNEL = 'channel'
    SERVER = 'server'
    OWNER = 'owner'
    GENE = 'gene'
    WEB = 'web'


@dataclass(frozen=True)
class Offering:
    """What one available() pass has so far: the offers made (in order), the channels listed, and a memo for work
    several offers share."""
    offered: dict
    channels: dict
    memo: dict


def _frozen(value):
    """Read-only all the way down (mappings and lists), so no spec's metadata is editable through another's."""
    if isinstance(value, Mapping):
        return MappingProxyType({key: _frozen(item) for key, item in value.items()})
    return tuple(_frozen(item) for item in value) if isinstance(value, list | tuple) else value


@dataclass(frozen=True)
class ToolSpec:
    """One tool. `args` maps each argument to its JSON-schema property (all required, no nesting); a string property may
    carry 'ref': 'channel' | 'message', executor metadata the wire schema leaves out. `offer(actions, offering)` is an
    async function returning the offer dict this turn, or None."""
    name: str
    description: str
    args: Mapping[str, Mapping[str, Any]]
    scope: Scope
    effect: Effect
    verify: Verify
    offer: Callable[[Any, Offering], Awaitable[dict | None]]
    terminal: bool = False
    reads_private: bool = False
    tunable: Mapping[str, tuple[int, int]] = field(default_factory=dict)

    def __post_init__(self):
        if not re.fullmatch(r'[a-z][a-z0-9_]*', self.name):
            raise ValueError(f'tool name {self.name!r} is not snake case')
        if self.effect is not Effect.READ and self.verify is Verify.NONE:
            raise ValueError(f'{self.name}: a tool with an effect must declare how it is verified')
        if not isinstance(self.description, str):
            raise ValueError(f'{self.name}: the description is a fixed string')
        object.__setattr__(self, 'args', _frozen(self.args))
        object.__setattr__(self, 'tunable', _frozen(self.tunable))


_TOOLS: dict[str, tuple[ToolSpec, Callable]] = {}


async def legacy_run(actions, action):
    """Every tool runs through today's Actions.execute until its body moves (E-5, B-5)."""
    return await actions.execute(action)


def register(spec: ToolSpec, run: Callable):
    if spec.name in _TOOLS:
        raise ValueError(f'tool {spec.name} is registered twice')
    _TOOLS[spec.name] = (spec, run)


def register_legacy(name, description, args, scope, effect, verify, offer, **flags):
    """Register a spec whose body still runs through Actions.execute."""
    register(ToolSpec(name, description, args, scope, effect, verify, offer, **flags), legacy_run)


def _load():
    for module in ('fri.agent.tools.specs', 'fri.surface.tools.specs'):
        importlib.import_module(module)


def registry() -> tuple[ToolSpec, ...]:
    """Every registered tool, in one fixed order (legacy.OFFER's, then any other by registration), whichever module
    registered first."""
    _load()
    rank = {name: index for index, name in enumerate(OFFER)}
    return tuple(sorted((spec for spec, _ in _TOOLS.values()), key=lambda spec: rank.get(spec.name, len(rank))))


def runner(name: str) -> Callable:
    _load()
    return _TOOLS[name][1]
