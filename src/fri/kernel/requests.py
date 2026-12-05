"""The only way a provider request is built (I-1): parts are `Readable`s or `Fixed` text."""

from __future__ import annotations

from dataclasses import dataclass

from .audience import Audience
from .evidence import Fixed, Readable, ReadSet


@dataclass(frozen=True)
class ProviderRequest:
    audience: Audience
    parts: tuple[Readable | Fixed, ...]
    read_set: ReadSet


def assemble(audience: Audience, parts) -> ProviderRequest:
    parts = tuple(parts)
    read_set = ReadSet()
    for part in parts:
        if isinstance(part, Readable):
            if not part.audience.allows(audience):
                raise ValueError("a part's audience does not cover the request's audience")
            read_set |= part.read_set
        elif not isinstance(part, Fixed):
            raise TypeError("parts must be Readable or Fixed")
    return ProviderRequest(audience, parts, read_set)
