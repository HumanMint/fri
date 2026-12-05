from types import SimpleNamespace

import discord
import pytest
from discord_fakes import OWNER, FakeChannel, dm, thread

from fri.kernel import discord_transport as dt
from fri.kernel.audience import Audience, Kind
from fri.kernel.discord_transport import audience_of, audience_of_target, everyone_can_read
from fri.kernel.ids import ChannelId, ConversationId, UserId
from fri.kernel.policy import Refused


def test_a_dm_is_bound_to_its_member():
    assert audience_of_target(dm(50, 7)) == Audience.dm(UserId("7"), ConversationId("private:50"))
    assert not everyone_can_read(dm())


def test_the_owners_dm_is_the_owner_audience(monkeypatch):
    monkeypatch.setattr(dt, "_client", SimpleNamespace(owner_id=OWNER, get_channel=lambda i: None))
    assert audience_of_target(dm(51, OWNER)) == Audience.owner(UserId(str(OWNER)))


def test_a_channel_everyone_can_read():
    got = audience_of_target(FakeChannel(10))
    assert got == Audience.channel(ConversationId("public:10"), everyone_can_read=True)


@pytest.mark.parametrize(
    "channel",
    [
        FakeChannel(deny=True),  # a deny overwrite on view
        FakeChannel(view=False),
        FakeChannel(history=False),
        FakeChannel(nsfw=True),
    ],
)
def test_a_restricted_channel(channel):
    got = audience_of_target(channel)
    assert got.kind is Kind.CHANNEL and got.everyone_can_read is False


def test_threads_take_their_parents_readability():
    assert audience_of_target(thread(FakeChannel(10))).everyone_can_read
    assert not audience_of_target(thread(FakeChannel(10, deny=True))).everyone_can_read
    assert not audience_of_target(thread(None)).everyone_can_read  # parent not cached: restricted
    private = thread(FakeChannel(10), discord.ChannelType.private_thread)
    assert audience_of_target(private).everyone_can_read is False
    assert audience_of_target(thread(FakeChannel(10), thread_id=31)).conversation == ConversationId("public:31")


def test_a_fetched_parent_is_judged_instead_of_the_cache():
    stale = FakeChannel(10)  # the cache hasn't seen the new overwrite yet
    assert everyone_can_read(stale) and not everyone_can_read(stale, FakeChannel(10, deny=True))


def test_a_target_with_no_audience_is_refused():
    with pytest.raises(Refused):
        audience_of_target(object())


# ---- audience_of(channel_id): the cache lookup that answers through audience_of_target ------


class Cache:
    """A client whose cache holds some channels and whose fetch must never be used."""

    def __init__(self, *channels, owner_id=None):
        self.cached = {c.id: c for c in channels}
        self.owner_id = owner_id
        self.fetched = []

    def get_channel(self, channel_id):
        return self.cached.get(channel_id)

    async def fetch_channel(self, channel_id):
        self.fetched.append(channel_id)
        raise AssertionError("audience_of never fetches")


@pytest.fixture
def install(monkeypatch):
    def put(client):
        monkeypatch.setattr(dt, "_client", client)
        return client

    return put


def test_a_cached_channel_is_answered_through_audience_of_target(install):
    public, closed, side = FakeChannel(10), FakeChannel(11, deny=True), thread(FakeChannel(12), thread_id=30)
    install(Cache(public, closed, side))
    for channel in (public, closed, side):
        assert audience_of(ChannelId(str(channel.id))) == audience_of_target(channel)
    assert audience_of(ChannelId("10")).everyone_can_read
    assert not audience_of(ChannelId("11")).everyone_can_read
    assert audience_of(ChannelId("30")).conversation == ConversationId("public:30")  # its own ID


def test_a_cached_dm_and_the_owners_dm(install):
    install(Cache(dm(50, 7), dm(51, OWNER), owner_id=OWNER))
    assert audience_of(ChannelId("50")) == Audience.dm(UserId("7"), ConversationId("private:50"))
    assert audience_of(ChannelId("51")) == Audience.owner(UserId(str(OWNER)))


def test_an_uncached_id_or_nothing_installed_is_the_narrowest_audience(install):
    install(None)
    narrow = Audience.channel(ConversationId("public:77"), everyone_can_read=False)
    assert audience_of(ChannelId("77")) == narrow  # nothing installed
    client = install(Cache(FakeChannel(10)))
    assert audience_of(ChannelId("77")) == narrow  # not in the cache
    assert client.fetched == []  # and no fetch to look for it
    install(Cache(SimpleNamespace(id=78)))  # cached, but neither a channel nor a DM
    assert audience_of(ChannelId("78")) == Audience.channel(ConversationId("public:78"), everyone_can_read=False)


def test_a_cached_channel_that_cannot_be_resolved_does_not_widen_its_audience(install):
    class Broken:
        id = 79
        guild = None  # no recipient either: a DM it can't resolve

    install(Cache(Broken()))
    assert audience_of(ChannelId("79")) == Audience.channel(ConversationId("public:79"), everyone_can_read=False)


def test_a_non_channel_id_is_refused(install):
    install(Cache(FakeChannel(10)))
    for bad in ("10", 10, None):
        with pytest.raises(TypeError):
            audience_of(bad)


def test_make_transport_gives_audience_of_its_client_and_nothing_is_fetched(monkeypatch):
    monkeypatch.setattr(dt, "_client", None)
    client = Cache(FakeChannel(10), thread(FakeChannel(12), thread_id=30), dm(51, OWNER), owner_id=OWNER)
    dt.make_transport(client, [])
    assert audience_of(ChannelId("10")).everyone_can_read
    assert audience_of(ChannelId("30")).conversation == ConversationId("public:30")
    assert audience_of(ChannelId("51")) == Audience.owner(UserId(str(OWNER)))
    assert audience_of(ChannelId("99")) == Audience.channel(ConversationId("public:99"), everyone_can_read=False)
    assert client.fetched == []
