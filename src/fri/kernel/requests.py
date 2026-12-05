"""The only way a provider request is built (I-1): parts are `Readable`s, `Formatted` or `Fixed`
text, each with a role and an optional cache mark. Scaffolding (the model, effort, betas, output
schema) is typed `Options`, never a part, and no plain string enters a request except through a
part."""

from __future__ import annotations

import enum
from dataclasses import dataclass, field

from .audience import Audience
from .evidence import Fixed, Formatted, Readable, ReadSet
from .policy import check_reach


class Role(enum.Enum):
    SYSTEM = "system"
    USER = "user"
    ASSISTANT = "assistant"


class Effort(enum.Enum):
    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"
    XHIGH = "xhigh"
    MAX = "max"


class Cache(enum.Enum):
    EPHEMERAL = "ephemeral"
    HOUR = "hour"


_CONTENT = (Readable, Formatted, Fixed)


def _fixed_text(value: object) -> bool:
    return type(value) is Fixed and type(value.text) is str


@dataclass(frozen=True)
class Part:
    content: Readable | Formatted | Fixed
    role: Role = Role.USER
    cache: Cache | None = None

    def __post_init__(self) -> None:
        if type(self.content) not in _CONTENT:
            raise TypeError("a part's content is a Readable, Formatted or Fixed")
        if type(self.role) is not Role:
            raise TypeError("role must be a Role")
        if self.cache is not None and type(self.cache) is not Cache:
            raise TypeError("cache must be a Cache or None")


@dataclass(frozen=True)
class Options:
    model: Fixed
    effort: Effort | None = None
    betas: tuple[Fixed, ...] = ()
    output_schema: Fixed | None = None

    def __post_init__(self) -> None:
        if not _fixed_text(self.model):
            raise TypeError("model is Fixed text")
        if self.effort is not None and type(self.effort) is not Effort:
            raise TypeError("effort must be an Effort or None")
        if type(self.betas) is not tuple or not all(_fixed_text(b) for b in self.betas):
            raise TypeError("betas is a tuple of Fixed text")
        if self.output_schema is not None and not _fixed_text(self.output_schema):
            raise TypeError("output_schema is Fixed text or None")


def read_set_of(parts: tuple[Part, ...]) -> ReadSet:
    """What the parts' contents carry; `Fixed` carries none and options add nothing."""
    return ReadSet.of(p.content for p in parts if type(p.content) is not Fixed)


@dataclass(frozen=True)
class ProviderRequest:
    audience: Audience
    parts: tuple[Part, ...]
    options: Options | None = None
    read_set: ReadSet = field(init=False)  # always derived from the parts' contents

    def __post_init__(self) -> None:
        if type(self.audience) is not Audience:
            raise TypeError("audience must be an Audience")
        if self.options is not None and type(self.options) is not Options:
            raise TypeError("options must be Options or None")
        parts = tuple(p if type(p) is Part else Part(p) for p in self.parts)
        object.__setattr__(self, "parts", parts)
        object.__setattr__(self, "read_set", read_set_of(parts))


def assemble(audience: Audience, parts, options: Options | None = None) -> ProviderRequest:
    """Refuses (`Refused`) a part whose audience doesn't allow the request's audience."""
    request = ProviderRequest(audience, parts, options)
    check_reach(request.read_set, audience)
    return request
