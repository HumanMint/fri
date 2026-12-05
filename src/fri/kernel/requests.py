"""The only way a provider request is built (I-1): parts are `Readable`s, `Formatted` or `Fixed` text."""

from __future__ import annotations

from dataclasses import dataclass

from .audience import Audience
from .evidence import Fixed, Formatted, Readable, ReadSet
from .policy import check_reach


@dataclass(frozen=True)
class ProviderRequest:
    audience: Audience
    parts: tuple[Readable | Formatted | Fixed, ...]
    read_set: ReadSet = ReadSet()  # ignored: always derived from the parts

    def __post_init__(self) -> None:
        parts = tuple(self.parts)
        if not all(isinstance(p, (Readable, Formatted, Fixed)) for p in parts):
            raise TypeError("parts must be Readable, Formatted or Fixed")
        object.__setattr__(self, "parts", parts)
        object.__setattr__(
            self, "read_set", ReadSet.of(p for p in parts if not isinstance(p, Fixed))
        )


def assemble(audience: Audience, parts) -> ProviderRequest:
    """Refuses (`Refused`) a part whose audience doesn't allow the request's audience."""
    request = ProviderRequest(audience, parts)
    check_reach(request.read_set, audience)
    return request
