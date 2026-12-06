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
    # the same channel opened to everyone is wider too; the reverse narrows
    assert not restricted.allows(Audience.channel(C1, everyone_can_read=True))
    assert Audience.channel(C1, everyone_can_read=True).allows(restricted)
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
    assert open_c.allows(Audience.channel(C2, everyone_can_read=False))  # any channel of the server
    assert not Audience.channel(C2, everyone_can_read=False).allows(open_c)
    for target in (
        Audience.dm(U1, DM1),
        Audience.own(U1),
        Audience.shared(U1),
        Audience.owner(U1),  # the owner can read any channel everyone can read
        Audience.member_to_owner(U1, U2),
        Audience.server(),
    ):
        assert open_c.allows(target) and not closed.allows(target)


def test_shared_and_owner():
    shared = Audience.shared(U1)
    assert shared.allows(Audience.channel(C1, everyone_can_read=False))
    assert shared.allows(Audience.dm(U2, DM2)) and shared.allows(Audience.own(U2))
    assert shared.allows(Audience.owner(U1)) and shared.allows(Audience.owner(U2))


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
    assert Audience.shared(U1).allows(open_c)
    assert open_c.allows(Audience.owner(U1)) and not Audience.owner(U1).allows(open_c)


def test_member_to_owner_binding():
    a = Audience.member_to_owner(U1, U2)
    assert a.member == U1 and a.addressed_to == U2
    with pytest.raises(ValueError):
        Audience(Kind.MEMBER_TO_OWNER, member=U1)  # no owner
    with pytest.raises(ValueError):
        Audience(Kind.OWN, member=U1, addressed_to=U2)  # only this kind sets addressed_to
    with pytest.raises(ValueError):
        Audience(Kind.MEMBER_TO_OWNER, addressed_to=U2)  # no sender


def test_member_to_owner_allows():
    a = Audience.member_to_owner(U1, U2)
    assert a.allows(a) and a.allows(Audience.own(U1)) and a.allows(Audience.dm(U1, DM1))
    assert a.allows(Audience.owner(U2))
    assert not a.allows(Audience.channel(C1, everyone_can_read=True))
    assert not a.allows(Audience.dm(U2, DM2))  # another member's DM, even the owner's
    assert not a.allows(Audience.own(U2))
    assert not a.allows(Audience.owner(U1))  # a different owner
    assert not a.allows(Audience.shared(U1))
    assert not a.allows(Audience.member_to_owner(U1, U1))
    assert not a.allows(Audience.member_to_owner(U2, U2))


def test_member_to_owner_as_a_target():
    a = Audience.member_to_owner(U1, U2)
    assert Audience.shared(U1).allows(a)
    assert not Audience.dm(U1, DM1).allows(a)  # the owner can't read a member's DM
    assert not Audience.own(U1).allows(a)
    assert not Audience.owner(U2).allows(a)
    assert not Audience.channel(C1, everyone_can_read=False).allows(a)


def test_server_audience():
    server = Audience.server()
    assert server.member is None and server.conversation is None and not server.everyone_can_read
    for bad in (
        dict(member=U1),
        dict(conversation=C1),
        dict(everyone_can_read=True),
        dict(addressed_to=U1),
    ):
        with pytest.raises(ValueError):
            Audience(Kind.SERVER, **bad)


def test_nowhere_allows_nothing_and_is_allowed_by_nothing():
    nowhere = Audience.nowhere()
    assert nowhere.kind is Kind.NOWHERE
    assert nowhere.member is None and nowhere.conversation is None and not nowhere.everyone_can_read
    for bad in (dict(member=U1), dict(conversation=C1), dict(everyone_can_read=True), dict(addressed_to=U1)):
        with pytest.raises(ValueError):
            Audience(Kind.NOWHERE, **bad)
    for name, other in ALL.items():
        assert not nowhere.allows(other), name
        assert not other.allows(nowhere), name  # not even from a SERVER or an open channel
    assert not nowhere.allows(nowhere)  # equality is no way in


ALL = {
    "own": Audience.own(U1),
    "dm": Audience.dm(U1, DM1),
    "open": Audience.channel(C1, everyone_can_read=True),
    "closed": Audience.channel(C1, everyone_can_read=False),
    "owner": Audience.owner(U1),
    "shared": Audience.shared(U1),
    "m2o": Audience.member_to_owner(U2, U1),  # member 2 wrote to owner 1
    "server": Audience.server(),
}
EVERYWHERE = set(ALL)
REACHES = {  # source -> every target kind it may reach
    "own": {"own", "dm", "owner"},
    "dm": {"dm", "owner"},
    "open": EVERYWHERE,
    "closed": {"closed"},
    "owner": {"owner", "dm"},
    "shared": EVERYWHERE,
    "m2o": {"m2o", "owner"},
    "server": EVERYWHERE,
}


@pytest.mark.parametrize("source", ALL)
def test_the_whole_matrix(source):
    for name, target in ALL.items():
        assert ALL[source].allows(target) == (name in REACHES[source]), (source, name)


def test_kind_must_be_a_kind():
    for bad in ("own", "member_to_owner", 1, None):
        with pytest.raises(TypeError):
            Audience(bad, member=U1)  # a bare string must not fall into a branch of allows()


def test_bindings_are_exactly_typed():
    for flag in ("false", "", 1, 0, None, "x"):
        with pytest.raises(TypeError):
            Audience(Kind.CHANNEL, conversation=C1, everyone_can_read=flag)
    for bad in ("1", 1, b"1"):
        with pytest.raises(TypeError):
            Audience(Kind.OWN, member=bad)
        with pytest.raises(TypeError):
            Audience(Kind.MEMBER_TO_OWNER, member=U1, addressed_to=bad)
    for bad in ("public:10", 10, DM1.channel_id):
        with pytest.raises(TypeError):
            Audience(Kind.CHANNEL, conversation=bad, everyone_can_read=False)
    # a channel id is not a member id, though both are digit strings
    with pytest.raises(TypeError):
        Audience(Kind.OWN, member=ChannelId("1"))
    assert Audience.channel(C1, everyone_can_read=False).everyone_can_read is False
