import asyncio
import copy
import dataclasses

import pytest

from fri.kernel import epochs, policy, sinks
from fri.kernel.audience import Audience
from fri.kernel.evidence import Authorized as AliasedAuthorized
from fri.kernel.evidence import (
    Fixed,
    Readable,
    ReadSet,
    SourceRef,
)
from fri.kernel.ids import ConversationId, UserId
from fri.kernel.policy import Refused

U1, U2 = UserId("1"), UserId("2")
OWN = Audience.own(U1)
DM1 = Audience.dm(U1, ConversationId("private:1"))
PUB = Audience.channel(ConversationId("public:10"), everyone_can_read=True)
REF = SourceRef("message", "9")


def readable(source, audience=OWN):
    """Evidence read at the current epoch of REF."""
    return Readable("what they said", {REF}, audience, ReadSet({(REF, source.current(REF))}))


def build_effect(r):
    return policy.authorize(
        U1, "reply", DM1, {"content": r}, offered=frozenset({"reply"}), effect_id="e1"
    )


@pytest.fixture
def seen():
    seen = {"send": []}

    async def discord_transport(effect, recheck):
        recheck(effect.audience)  # a send transport rechecks its live destination
        seen["send"].append(effect)
        return "receipt"

    sinks.install(discord_transport=discord_transport)
    return seen


CASES = [
    ("send", sinks.send, build_effect, "check_before_send"),
]


@pytest.mark.parametrize("name,sink,build,check", CASES)
def test_fresh_reaches_transport_and_stale_does_not(source, seen, name, sink, build, check):
    out = asyncio.run(sink(build(readable(source))))
    assert len(seen[name]) == 1
    assert out == "receipt"
    stale = readable(source)
    source.bump([REF])
    with pytest.raises(epochs.Stale) as e:
        asyncio.run(sink(build(stale)))
    assert e.value.refs == {REF}
    assert len(seen[name]) == 1


@pytest.mark.parametrize("name,sink,build,check", CASES)
def test_patching_one_check_lets_only_that_sink_through(
    source, seen, monkeypatch, name, sink, build, check
):
    stale = readable(source)
    source.bump([REF])
    monkeypatch.setattr(sinks, check, lambda *args: None)
    asyncio.run(sink(build(stale)))
    assert len(seen[name]) == 1
    for other_name, other_sink, other_build, _ in CASES:
        if other_name != name:
            with pytest.raises(epochs.Stale):
                asyncio.run(other_sink(other_build(stale)))


def test_wrong_types_are_refused(source, seen):
    with pytest.raises(TypeError):
        asyncio.run(sinks.send("text"))


def test_not_installed_and_install_per_sink(source):
    effect = build_effect(readable(source))
    with pytest.raises(RuntimeError):
        asyncio.run(sinks.send(effect))

    async def noop(*args):
        return "ok"

    async def send_transport(effect, recheck):
        recheck(effect.audience)
        return "ok"

    sinks.install(discord_transport=send_transport)  # one sink at a time
    assert asyncio.run(sinks.send(effect)) == "ok"
    with pytest.raises(RuntimeError):
        sinks.install(discord_transport=noop)


def test_a_readable_labelled_nowhere_reaches_no_sink(source):
    lost = readable(source, Audience.nowhere())
    for audience in (OWN, DM1, PUB, Audience.server(), Audience.nowhere()):
        with pytest.raises(Refused):
            policy.check_reach(lost.read_set, audience)


# ---- send: reach and destination


def effect_without_the_reach_check(monkeypatch, audience, read_set_of):
    """A stamped effect whose evidence may not reach its audience: authorize() with its reach
    check off, to test the sink's own."""
    with monkeypatch.context() as m:
        m.setattr(policy, "check_reach", lambda *args: None)
        return policy.authorize(
            U1,
            "reply",
            audience,
            {"content": read_set_of},
            offered=frozenset({"reply"}),
            effect_id="e",
        )


def test_send_refuses_evidence_that_may_not_reach_the_target(source, seen, monkeypatch):
    dm_evidence = readable(source, DM1)
    bypass = effect_without_the_reach_check(monkeypatch, PUB, dm_evidence)
    with pytest.raises(Refused):
        asyncio.run(sinks.send(bypass))
    assert not seen["send"]
    ok = build_effect(dm_evidence)
    assert asyncio.run(sinks.send(ok)) == "receipt"
    monkeypatch.setattr(sinks, "check_audience", lambda effect: None)  # the mutant
    assert asyncio.run(sinks.send(bypass)) == "receipt"


def test_send_refuses_an_effect_authorize_did_not_stamp(source, seen, monkeypatch):
    good = build_effect(readable(source))
    other = policy.authorize(
        U1, "pin", DM1, {"count": Fixed(1)}, offered=frozenset({"pin"}), effect_id="e9"
    )
    copied = copy.copy(good)
    object.__setattr__(copied, "payload", other.payload)
    in_place = copy.copy(good)
    object.__setattr__(in_place, "audience", PUB)
    forged = [
        dataclasses.replace(good, payload={"content": "other words"}),  # replace keeps the stamp
        dataclasses.replace(good, audience=PUB),
        dataclasses.replace(good, effect_id="e2"),
        copied,
        in_place,
        AliasedAuthorized(U1, "reply", DM1, {}, ReadSet(), "e1"),  # built by hand
        AliasedAuthorized(U1, "reply", DM1, {}, ReadSet(), "e1", stamp=good.stamp),
    ]
    for effect in forged:
        with pytest.raises(Refused, match="authorize"):
            asyncio.run(sinks.send(effect))
    assert not seen["send"]
    assert asyncio.run(sinks.send(good)) == "receipt"  # the real one still goes
    monkeypatch.setattr(sinks, "check_stamp", lambda effect: None)  # the mutant: only this check
    assert asyncio.run(sinks.send(forged[-1])) == "receipt"


def test_recheck_refuses_a_destination_other_than_the_grant(source, monkeypatch):
    outcomes = []

    async def transport(effect, recheck):
        for destination in (
            effect.audience,
            PUB,
            Audience.dm(U2, ConversationId("private:2")),
            effect.audience,  # the last recheck is the one that counts
        ):
            try:
                recheck(destination)
                outcomes.append("ok")
            except Refused:
                outcomes.append("refused")

    sinks.install(discord_transport=transport)
    effect = build_effect(readable(source))
    asyncio.run(sinks.send(effect))
    assert outcomes == ["ok", "refused", "refused", "ok"]
    monkeypatch.setattr(sinks, "check_destination", lambda effect, destination: None)
    outcomes.clear()
    asyncio.run(sinks.send(effect))
    assert outcomes == ["ok", "ok", "ok", "ok"]


def test_send_refuses_a_transport_that_never_rechecked(source):
    async def careless(effect, recheck):
        return "wrote to wherever"

    async def wrong_destination(effect, recheck):
        recheck(PUB)

    async def checked_then_failed(effect, recheck):
        recheck(effect.audience)
        try:
            recheck(PUB)  # the last recheck failed, and the transport swallowed it
        except Refused:
            pass

    for transport in (careless, wrong_destination, checked_then_failed):
        sinks._transport["send"] = transport
        with pytest.raises((RuntimeError, Refused)):
            asyncio.run(sinks.send(build_effect(readable(source))))


def test_recheck_also_revalidates_epochs(source):
    effect_read = readable(source)

    async def transport(effect, recheck):
        source.bump([REF])  # a withdrawal lands while the transport waits
        recheck(effect.audience)

    sinks.install(discord_transport=transport)
    with pytest.raises(epochs.Stale):
        asyncio.run(sinks.send(build_effect(effect_read)))
