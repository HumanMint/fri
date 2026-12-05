import pytest

from fri.kernel.audience import Audience, Kind
from fri.kernel.ids import ChannelId, ConversationId, GuildId, MessageId, UserId

U1, U2 = UserId("111"), UserId("222")
DM1, DM2 = ConversationId("private:111"), ConversationId("private:222")
C1, C2 = ConversationId("public:10"), ConversationId("public:20")


@pytest.mark.parametrize("cls", [GuildId, UserId, ChannelId, MessageId])
def test_plain_ids(cls):
    assert cls("123") == "123"
    for bad in ("", "abc", "12a", "-1", "1" * 26, " 1"):
        with pytest.raises(ValueError):
            cls(bad)
    with pytest.raises(ValueError):
        cls(123)


def test_conversation_id():
    c = ConversationId("private:42")
    assert c.private and c.channel_id == ChannelId("42")
    assert not ConversationId("public:7").private
    for bad in ("42", "group:1", "public:", "public:x", "private:1:2"):
        with pytest.raises(ValueError):
            ConversationId(bad)


def test_binding_is_validated():
    with pytest.raises(ValueError):
        Audience(Kind.OWN)
    with pytest.raises(ValueError):
        Audience(Kind.OWNER)
    with pytest.raises(ValueError):
        Audience(Kind.OWNER, member=U1, conversation=DM1)
    with pytest.raises(ValueError):
        Audience.dm(U1, C1)  # a DM needs a private conversation
    with pytest.raises(ValueError):
        Audience.channel(DM1, everyone_can_read=True)
    with pytest.raises(ValueError):
        Audience(Kind.DM, member=U1, conversation=DM1, everyone_can_read=True)


def test_denials_from_the_amendment():
    assert not Audience.dm(U1, DM1).allows(Audience.dm(U2, DM2))  # one member's DM to another's
    assert not Audience.dm(U1, DM1).allows(Audience.channel(C1, everyone_can_read=True))
    restricted = Audience.channel(C1, everyone_can_read=False)
    assert not restricted.allows(Audience.channel(C2, everyone_can_read=True))  # to a wider one
    assert not restricted.allows(Audience.dm(U1, DM1))
    assert not restricted.allows(Audience.own(U1))


def test_own():
    own = Audience.own(U1)
    assert own.allows(own) and own.allows(Audience.dm(U1, DM1))
    assert not own.allows(Audience.dm(U2, DM2))
    assert not own.allows(Audience.own(U2))
    assert not own.allows(Audience.channel(C1, everyone_can_read=True))
    assert not own.allows(Audience.owner(U2))


def test_dm():
    dm = Audience.dm(U1, DM1)
    assert dm.allows(dm)
    assert not dm.allows(Audience.own(U1))
    assert not dm.allows(Audience.dm(U1, ConversationId("private:999")))


def test_channel():
    open_c = Audience.channel(C1, everyone_can_read=True)
    closed = Audience.channel(C1, everyone_can_read=False)
    assert open_c.allows(open_c) and closed.allows(closed)
    assert open_c.allows(Audience.channel(C2, everyone_can_read=True))
    assert not open_c.allows(Audience.channel(C2, everyone_can_read=False))
    for target in (Audience.dm(U1, DM1), Audience.own(U1), Audience.shared(U1)):
        assert open_c.allows(target) and not closed.allows(target)
    assert not open_c.allows(Audience.owner(U1))


def test_shared_and_owner():
    shared = Audience.shared(U1)
    assert shared.allows(Audience.channel(C1, everyone_can_read=False))
    assert shared.allows(Audience.dm(U2, DM2)) and shared.allows(Audience.own(U2))
    assert not shared.allows(Audience.owner(U1))


def test_owner_is_bound_to_the_owner():
    owner = Audience.owner(U1)
    assert owner.allows(owner) and owner.allows(Audience.dm(U1, DM1))
    assert not owner.allows(Audience.dm(U2, DM2))  # another member's DM
    assert not owner.allows(Audience.owner(U2))
    assert not owner.allows(Audience.channel(C1, everyone_can_read=True))
    assert not owner.allows(Audience.own(U1)) and not owner.allows(Audience.shared(U1))
    # the owner's own words may go into an OWNER request, and not another owner's
    assert Audience.dm(U1, DM1).allows(owner) and Audience.own(U1).allows(owner)
    assert not Audience.dm(U2, DM2).allows(owner) and not Audience.own(U2).allows(owner)
    assert not Audience.dm(U1, DM1).allows(Audience.owner(U2))


def test_not_symmetric():
    own, dm = Audience.own(U1), Audience.dm(U1, DM1)
    assert own.allows(dm) and not dm.allows(own)
    open_c = Audience.channel(C1, everyone_can_read=True)
    assert open_c.allows(dm) and not dm.allows(open_c)
    assert Audience.shared(U1).allows(open_c) and not open_c.allows(Audience.owner())
