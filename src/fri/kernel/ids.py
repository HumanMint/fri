"""Typed Discord IDs. The store keeps IDs as strings, so these are validated `str` subclasses."""

from __future__ import annotations

import functools
import re
import zoneinfo


class _Id(str):
    __slots__ = ()
    _pattern = re.compile(r"[0-9]{1,25}")

    def __new__(cls, value: str) -> _Id:
        if not isinstance(value, str) or not cls._pattern.fullmatch(value):
            raise ValueError(f"invalid {cls.__name__}")
        return super().__new__(cls, value)


class GuildId(_Id):
    __slots__ = ()


class UserId(_Id):
    __slots__ = ()


class ChannelId(_Id):
    __slots__ = ()


class MessageId(_Id):
    __slots__ = ()


class ConversationId(_Id):
    """`private:<n>` (a DM or the member's panel) or `public:<n>` (a server channel)."""

    __slots__ = ()
    _pattern = re.compile(r"(private|public):[0-9]{1,25}")

    @property
    def private(self) -> bool:
        return self.startswith("private:")

    @property
    def channel_id(self) -> ChannelId:
        return ChannelId(self.partition(":")[2])


@functools.cache
def _zones() -> frozenset[str]:
    return frozenset(zoneinfo.available_timezones())


class ZoneKey(_Id):
    """An IANA zone name from the installed tz database (`Europe/Paris`): one of a fixed set, so
    it says which zone and carries no free text. A payload leaf; `kernel.zone` renders it."""

    __slots__ = ()

    def __new__(cls, value: str) -> ZoneKey:
        # the exact str the buffer holds, so a str subclass can't pass on a lying __eq__
        raw = str.__str__(value) if isinstance(value, str) else None  # exact copy, no subclass code
        if raw is None or raw not in _zones():
            raise ValueError("invalid ZoneKey")
        return str.__new__(cls, raw)
