import discord
import pytest
from discord_fakes import OWNER, FakeChannel, dm, thread

from fri.kernel.audience import Audience, Kind
from fri.kernel.discord_transport import audience_of, everyone_can_read
from fri.kernel.ids import ConversationId, UserId
from fri.kernel.policy import Refused


def test_a_dm_is_bound_to_its_member():
    assert audience_of(dm(50, 7)) == Audience.dm(UserId("7"), ConversationId("private:50"))
    assert not everyone_can_read(dm())


def test_the_owners_dm_is_the_owner_audience():
    assert audience_of(dm(51, OWNER), owner_id=OWNER) == Audience.owner(UserId(str(OWNER)))


def test_a_channel_everyone_can_read():
    got = audience_of(FakeChannel(10))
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
    got = audience_of(channel)
    assert got.kind is Kind.CHANNEL and got.everyone_can_read is False


def test_threads_take_their_parents_readability():
    assert audience_of(thread(FakeChannel(10))).everyone_can_read
    assert not audience_of(thread(FakeChannel(10, deny=True))).everyone_can_read
    assert not audience_of(thread(None)).everyone_can_read  # parent not cached: restricted
    private = thread(FakeChannel(10), discord.ChannelType.private_thread)
    assert audience_of(private).everyone_can_read is False
    assert audience_of(thread(FakeChannel(10), thread_id=31)).conversation == ConversationId("public:31")


def test_a_fetched_parent_is_judged_instead_of_the_cache():
    stale = FakeChannel(10)  # the cache hasn't seen the new overwrite yet
    assert everyone_can_read(stale) and not everyone_can_read(stale, FakeChannel(10, deny=True))


def test_a_target_with_no_audience_is_refused():
    with pytest.raises(Refused):
        audience_of(object())
