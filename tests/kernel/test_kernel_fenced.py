import asyncio

import pytest

from fri.kernel import epochs, fenced
from fri.kernel.audience import Audience
from fri.kernel.evidence import SourceRef, from_message
from fri.kernel.ids import ChannelId, ConversationId, MessageId, UserId
from fri.kernel.policy import Refused

U1, U2 = UserId("1"), UserId("2")
OWN = Audience.own(U1)
CHAN = ChannelId("11")
PUB = Audience.channel(ConversationId("public:11"), everyone_can_read=False)
M1, M2 = MessageId("1"), MessageId("2")
R1, R2 = SourceRef("message", M1), SourceRef("message", M2)
A1, A2 = SourceRef("member", U1), SourceRef("member", U2)
C = SourceRef("channel", CHAN)
ELSEWHERE = SourceRef("message", "99")


def fetching(source, bump, values=("old content", "new content"), author=U1):
    """A fetch whose first attempt has `bump` land while it is in flight."""
    calls = []

    async def fetch():
        calls.append(1)
        await asyncio.sleep(0)  # the fetch is in flight
        if len(calls) == 1:
            source.bump(bump)
        return values[min(len(calls), len(values)) - 1], author

    return calls, fetch


def test_a_fetch_by_id_with_an_edit_in_between_is_retried(source):
    calls, fetch = fetching(source, [R1])

    got = asyncio.run(fenced.fenced_fetch(M1, CHAN, lambda: PUB, fetch))
    assert len(calls) == 2 and got.value == "new content"  # the first result was thrown away
    assert got.sources == {R1, A1, C}
    assert got.read_set.pairs == {(R1, 1), (A1, 0), (C, 0)}  # all three, each at its epoch


async def _edit_and_forget(source, calls):
    calls.append(1)
    source.bump([R1, A1])  # an edit and a forget-me together: the member ref decides
    return "x", U1


def test_an_edit_together_with_a_member_bump_gives_none(source):
    calls = []
    got = asyncio.run(
        fenced.fenced_fetch(M1, CHAN, lambda: PUB, lambda: _edit_and_forget(source, calls))
    )
    assert got is None and len(calls) == 1


def test_an_unrelated_bump_forces_no_retry(source):
    calls, fetch = fetching(source, [ELSEWHERE, A2, SourceRef("channel", "77")])
    got = asyncio.run(fenced.fenced_fetch(M1, CHAN, lambda: PUB, fetch))
    assert len(calls) == 1 and got.value == "old content"


def test_a_fetch_that_keeps_moving_gives_up_after_two_retries(source):
    calls = []

    async def fetch():
        calls.append(1)
        source.bump([R1])
        return "never current", U1

    assert asyncio.run(fenced.fenced_fetch(M1, CHAN, lambda: PUB, fetch)) is None
    assert len(calls) == 3  # the first try and two retries, never the turn


def scanning(source, bump):
    calls = []

    async def scan():
        calls.append(1)
        await asyncio.sleep(0)
        if len(calls) == 1:
            source.bump(bump)
        return [(M1, U1, "a"), (M2, U2, "b")]

    return calls, scan


def test_a_scan_with_a_scanned_message_edited_is_retried(source):
    calls, scan = scanning(source, [R2])
    got = asyncio.run(fenced.fenced_scan(CHAN, lambda: PUB, scan))
    assert len(calls) == 2 and [g.value for g in got] == ["a", "b"]
    assert [g.sources for g in got] == [{R1, A1, C}, {R2, A2, C}]  # three each, never the fence
    assert all(len(g.read_set.pairs) == 3 for g in got)


def test_a_scan_with_an_unrelated_edit_is_not_retried(source):
    calls, scan = scanning(source, [ELSEWHERE])  # an edit to another message of the channel
    got = asyncio.run(fenced.fenced_scan(CHAN, lambda: PUB, scan))
    assert len(calls) == 1 and len(got) == 2


def test_a_scan_that_keeps_moving_gives_up(source):
    calls = []

    async def scan():
        calls.append(1)
        source.bump([R1])
        return [(M1, U1, "a")]

    assert asyncio.run(fenced.fenced_scan(CHAN, lambda: PUB, scan)) is None
    assert len(calls) == 3


def test_after_the_scan_a_bump_makes_only_what_it_touches_stale(source):
    async def scan():
        return [(M1, U1, "a"), (M2, U2, "b")]

    async def go():
        got = await fenced.fenced_scan(CHAN, lambda: PUB, scan)
        source.bump([ELSEWHERE])  # unrelated: nothing is stale
        epochs.validate(got[0].read_set)
        source.bump([R2])  # a scanned message is edited after the scan
        epochs.validate(got[0].read_set)
        with pytest.raises(epochs.Stale):
            epochs.validate(got[1].read_set)

    asyncio.run(go())


def test_from_message_binds_the_channel_to_the_audience(source):
    async def go():
        fence = epochs.fence()
        with pytest.raises(ValueError, match="another channel"):
            from_message("s", M1, U1, ChannelId("12"), PUB, fence)  # not the audience's channel
        assert from_message("s", M1, U1, CHAN, OWN, fence).audience == OWN  # no conversation
        dm = Audience.dm(U1, ConversationId("private:9"))
        assert from_message("s", M1, U1, ChannelId("9"), dm, fence).audience == dm
        for bad in (("1", U1, CHAN), (M1, "1", CHAN), (M1, U1, "11")):  # IDs are typed
            with pytest.raises(TypeError):
                from_message("s", *bad, PUB, fence)

    asyncio.run(go())


def test_a_fence_covers_only_the_refs_it_is_asked_about(source):
    async def go():
        fence = epochs.fence()
        source.bump([R1])
        epochs.check_fence(fence, [R2, A1, C])
        with pytest.raises(epochs.FenceMoved) as e:
            epochs.check_fence(fence, [R1, R2])
        assert e.value.refs == {R1}
        epochs.check_fence(epochs.fence(), [R1])  # a fence taken after the bump sees nothing

    asyncio.run(go())


# ---- the audience is read live, right after the fence

OPEN = Audience.channel(ConversationId("public:11"), everyone_can_read=True)
CLOSED = Audience.channel(ConversationId("public:11"), everyone_can_read=False)


def public_send(evidence):
    from fri.kernel import policy

    return policy.authorize(
        U1, "reply", OPEN, {"content": evidence}, offered=frozenset({"reply"}), effect_id="e"
    )


def test_a_retry_after_an_edit_asks_for_the_audience_again(source):
    live, seen = {"aud": OPEN}, []

    async def fetch():
        seen.append(live["aud"])
        await asyncio.sleep(0)
        if len(seen) == 1:
            live["aud"] = CLOSED
            source.bump([R1])
        return "words", U1

    got = asyncio.run(fenced.fenced_fetch(M1, CHAN, lambda: live["aud"], fetch))
    assert seen == [OPEN, CLOSED] and got.audience == CLOSED
    with pytest.raises(Refused):
        public_send(got)


def test_the_audience_is_read_after_the_fence_with_no_await_between(source, monkeypatch):
    order = []
    real = epochs.fence
    monkeypatch.setattr(epochs, "fence", lambda: (order.append("fence"), real())[1])

    async def fetch():
        order.append("fetch")
        return "x", U1

    def audience():
        order.append("audience")
        return PUB

    asyncio.run(fenced.fenced_fetch(M1, CHAN, audience, fetch))
    assert order == ["fence", "audience", "fetch"]
    order.clear()
    fenced.from_cache("c", M1, U1, CHAN, audience)
    assert order == ["fence", "audience"]  # from_cache too: the fence first


def test_an_edit_cannot_hide_a_later_authors_move_in_a_scan(source):
    calls = []

    async def scan():
        calls.append(1)
        source.bump([R1, A2])  # the first message edited, the second's author erased
        return [(M1, U1, "a"), (M2, U2, "b")]

    assert asyncio.run(fenced.fenced_scan(CHAN, lambda: PUB, scan)) is None
    assert len(calls) == 1
