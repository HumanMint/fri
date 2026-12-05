import asyncio

import pytest

from fri.kernel import epochs, fenced
from fri.kernel.audience import Audience
from fri.kernel.evidence import SourceRef, from_message
from fri.kernel.ids import ChannelId, ConversationId, MessageId, UserId

U1 = UserId("1")
OWN = Audience.own(U1)
CHAN = ChannelId("11")
PUB = Audience.channel(ConversationId("public:11"), everyone_can_read=False)
M1, M2 = MessageId("1"), MessageId("2")
R1, R2 = SourceRef("message", M1), SourceRef("message", M2)


def test_a_fetch_by_id_with_an_edit_in_between_is_retried(source):
    calls = []

    async def fetch():
        calls.append(1)
        await asyncio.sleep(0)  # the fetch is in flight
        if len(calls) == 1:
            source.bump([R1])  # the edit event lands before this reply is wrapped
            return "old content"
        return "new content"

    async def go():
        return await fenced.fenced_fetch(M1, PUB, fetch)

    got = asyncio.run(go())
    assert len(calls) == 2 and got.value == "new content"
    assert got.read_set.pairs == {(R1, 1)} and got.sources == {R1}


def test_a_fetch_that_keeps_moving_gives_up_after_two_retries(source):
    calls = []

    async def fetch():
        calls.append(1)
        source.bump([R1])
        return "never current"

    assert asyncio.run(fenced.fenced_fetch(M1, PUB, fetch)) is None
    assert len(calls) == 3  # the first try and two retries, never the turn


def test_the_fence_is_taken_before_the_await_by_api(source, monkeypatch):
    order = []
    real = epochs.fence
    monkeypatch.setattr(epochs, "fence", lambda ref: (order.append("fence"), real(ref))[1])

    async def fetch():
        order.append("fetch")
        return "x"

    asyncio.run(fenced.fenced_fetch(M1, PUB, fetch))
    assert order == ["fence", "fetch"]  # a caller passes no fence, so it can't be late


def test_a_scan_with_an_unrelated_edit_in_the_channel_is_retried(source):
    calls = []

    async def scan():
        calls.append(1)
        await asyncio.sleep(0)
        if len(calls) == 1:
            epochs.channel_changed(CHAN)  # an edit elsewhere in the channel while it was in flight
        return [(M1, "a"), (M2, "b")]

    async def go():
        return await fenced.fenced_scan(CHAN, PUB, scan)

    got = asyncio.run(go())
    assert len(calls) == 2
    # only each message's own pair is carried: nothing from the fence enters a read set
    assert [g.read_set.pairs for g in got] == [{(R1, 0)}, {(R2, 0)}]
    assert all(len(g.read_set.refs) == 1 for g in got)


def test_a_scan_that_keeps_moving_gives_up(source):
    calls = []

    async def scan():
        calls.append(1)
        epochs.channel_changed(CHAN)
        return [(M1, "a")]

    assert asyncio.run(fenced.fenced_scan(CHAN, PUB, scan)) is None
    assert len(calls) == 3


def test_after_the_scan_an_unrelated_edit_is_nothing_but_a_scanned_one_is_stale(source):
    other = ChannelId("12")

    async def scan():
        return [(M1, "a"), (M2, "b")]

    async def go():
        other_fence = epochs.fence_scan(other)  # taken before the edit below
        got = await fenced.fenced_scan(CHAN, PUB, scan)
        epochs.channel_changed(CHAN)  # an unrelated edit after the scan
        epochs.validate(got[0].read_set)
        epochs.check_fence(other_fence)  # another channel's counter did not move
        source.bump([R2])  # a scanned message is edited after the scan
        epochs.validate(got[0].read_set)
        with pytest.raises(epochs.Stale):
            epochs.validate(got[1].read_set)

    asyncio.run(go())


def test_a_scan_fence_must_match_the_audiences_channel(source):
    async def go():
        sibling = epochs.fence_scan(ChannelId("12"))
        with pytest.raises(ValueError, match="another channel"):
            from_message("s", M1, PUB, sibling)  # a different channel's fence
        with pytest.raises(ValueError, match="another channel"):
            from_message("s", M1, OWN, epochs.fence_scan(CHAN))  # no conversation to match
        assert from_message("s", M1, PUB, epochs.fence_scan(CHAN)).sources == {R1}
        dm = Audience.dm(U1, ConversationId("private:9"))
        assert from_message("s", M1, dm, epochs.fence_scan(ChannelId("9"))).audience == dm

    asyncio.run(go())


def test_from_cache_fences_at_wrap_time(source):
    async def go():
        got = fenced.from_cache("cached", M1, PUB)
        assert got.read_set.pairs == {(R1, 0)}
        source.bump([R1])
        assert fenced.from_cache("cached", M1, PUB).read_set.pairs == {(R1, 1)}

    asyncio.run(go())
