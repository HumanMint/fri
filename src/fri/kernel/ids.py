"""Typed Discord IDs. The store keeps IDs as strings, so these are validated `str` subclasses."""

from __future__ import annotations

import re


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
