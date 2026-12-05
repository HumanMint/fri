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
    # A row a member addressed to the owner themselves (a request, report or support intake). Only
    # those intake paths create it, as a fact about the row. Memory rows (I-5) never carry it.
    MEMBER_TO_OWNER = "member_to_owner"
    # Text drafted from several channels everyone can read (lore, a server bundle, a channel
    # summary): not bound to one conversation or member.
    SERVER = "server"
    # A fail-closed label for evidence whose readers can't be worked out (an origin that can't be
    # read, a user id that can't be typed): it allows nothing and nothing allows it. The only
    # mistake it can make is hiding something.
    NOWHERE = "nowhere"


@dataclass(frozen=True)
class Audience:
    kind: Kind
    member: UserId | None = None
    conversation: ConversationId | None = None
    everyone_can_read: bool = False
    addressed_to: UserId | None = None  # only MEMBER_TO_OWNER: the owner it was addressed to

    def __post_init__(self) -> None:
        if type(self.kind) is not Kind:
            raise TypeError("kind must be a Kind")
        for name, kind in (
            ("member", UserId),
            ("addressed_to", UserId),
            ("conversation", ConversationId),
        ):
            value = getattr(self, name)
            if value is not None and not isinstance(value, kind):
                raise TypeError(f"{name} must be a {kind.__name__}")
        if type(self.everyone_can_read) is not bool:
            raise TypeError("everyone_can_read must be a bool")
        need_member = self.kind not in (Kind.CHANNEL, Kind.SERVER, Kind.NOWHERE)
        need_conversation = self.kind in (Kind.DM, Kind.CHANNEL)
        if (self.addressed_to is not None) != (self.kind is Kind.MEMBER_TO_OWNER):
            raise ValueError(f"{self.kind.name} audience owner binding")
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
    def member_to_owner(cls, member: UserId, owner: UserId) -> Audience:
        return cls(Kind.MEMBER_TO_OWNER, member=member, addressed_to=owner)

    @classmethod
    def server(cls) -> Audience:
        return cls(Kind.SERVER)

    @classmethod
    def nowhere(cls) -> Audience:
        """Allows no target and is allowed by none, itself included (see `Kind.NOWHERE`)."""
        return cls(Kind.NOWHERE)

    @classmethod
    def shared(cls, member: UserId) -> Audience:
        return cls(Kind.SHARED, member=member)

    def allows(self, target: Audience) -> bool:
        """True only when every reader of `target` may read content bound to `self`."""
        if Kind.NOWHERE in (self.kind, target.kind):
            return False
        if self.kind is Kind.OWN:
            return target == self or (
                target.kind in (Kind.DM, Kind.OWNER) and target.member == self.member
            )
        if self.kind is Kind.DM:
            return target == self or (target.kind is Kind.OWNER and target.member == self.member)
        if self.kind is Kind.CHANNEL:
            if target.kind is Kind.CHANNEL and target.conversation == self.conversation:
                # the same channel opened to everyone is wider than a restricted one
                return self.everyone_can_read or not target.everyone_can_read
            # what everyone can read reaches everywhere in the server, restricted channels included
            return self.everyone_can_read
        if self.kind in (Kind.SHARED, Kind.SERVER):  # consented or public: everyone, the owner too
            return True
        if self.kind is Kind.OWNER:
            return target == self or (target.kind is Kind.DM and target.member == self.member)
        return (  # MEMBER_TO_OWNER: the sender's own, or the owner it was addressed to
            target == self
            or (target.kind in (Kind.OWN, Kind.DM) and target.member == self.member)
            or (target.kind is Kind.OWNER and target.member == self.addressed_to)
        )
