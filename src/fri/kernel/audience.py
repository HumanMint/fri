"""Who may read what: an audience is a kind plus what it is bound to (I-1)."""

from __future__ import annotations

import enum
from dataclasses import dataclass

from .ids import ConversationId, UserId


class Kind(enum.Enum):
    OWN = "own"  # the speaker's own words
    DM = "dm"
    CHANNEL = "channel"
    OWNER = "owner"
    SHARED = "shared"  # consented server-wide


@dataclass(frozen=True)
class Audience:
    kind: Kind
    member: UserId | None = None
    conversation: ConversationId | None = None
    everyone_can_read: bool = False

    def __post_init__(self) -> None:
        need_member = self.kind is not Kind.CHANNEL
        need_conversation = self.kind in (Kind.DM, Kind.CHANNEL)
        if need_member != (self.member is not None):
            raise ValueError(f"{self.kind.name} audience member binding")
        if need_conversation != (self.conversation is not None):
            raise ValueError(f"{self.kind.name} audience conversation binding")
        if self.everyone_can_read and self.kind is not Kind.CHANNEL:
            raise ValueError("only a CHANNEL audience can be readable by everyone")
        if self.kind is Kind.DM and not self.conversation.private:
            raise ValueError("DM audience needs a private conversation")
        if self.kind is Kind.CHANNEL and self.conversation.private:
            raise ValueError("CHANNEL audience needs a public conversation")

    @classmethod
    def own(cls, member: UserId) -> Audience:
        return cls(Kind.OWN, member=member)

    @classmethod
    def dm(cls, member: UserId, conversation: ConversationId) -> Audience:
        return cls(Kind.DM, member=member, conversation=conversation)

    @classmethod
    def channel(cls, conversation: ConversationId, *, everyone_can_read: bool) -> Audience:
        return cls(Kind.CHANNEL, conversation=conversation, everyone_can_read=everyone_can_read)

    @classmethod
    def owner(cls, member: UserId) -> Audience:
        return cls(Kind.OWNER, member=member)

    @classmethod
    def shared(cls, member: UserId) -> Audience:
        return cls(Kind.SHARED, member=member)

    def allows(self, target: Audience) -> bool:
        """True only when every reader of `target` may read content bound to `self`."""
        if self.kind is Kind.OWN:
            return target == self or (
                target.kind in (Kind.DM, Kind.OWNER) and target.member == self.member
            )
        if self.kind is Kind.DM:
            return target == self or (target.kind is Kind.OWNER and target.member == self.member)
        if self.kind is Kind.CHANNEL:
            if target.kind is Kind.CHANNEL and target.conversation == self.conversation:
                return True
            if not self.everyone_can_read:
                return False
            return target.kind in (Kind.DM, Kind.OWN, Kind.SHARED) or (
                target.kind is Kind.CHANNEL and target.everyone_can_read
            )
        if self.kind is Kind.SHARED:
            return target.kind is not Kind.OWNER
        return target == self or (target.kind is Kind.DM and target.member == self.member)
