import asyncio

import pytest

from fri.kernel import epochs, policy, sinks
from fri.kernel.audience import Audience
from fri.kernel.evidence import Fixed, Readable, ReadSet, SourceRef
from fri.kernel.ids import ConversationId, UserId

U1 = UserId("1")
OWN = Audience.own(U1)
DM = Audience.dm(U1, ConversationId("private:1"))
REF = SourceRef("message", "9")


def effect(evidence=None):
    payload = {"content": evidence} if evidence else {"count": Fixed(1)}
    return policy.authorize(U1, "reply", DM, payload, offered=frozenset({"reply"}), effect_id="e1")


def test_two_sends_overlap():
    running = peak = 0

    async def transport(effect, recheck):
        nonlocal running, peak
        running += 1
        peak = max(peak, running)
        await asyncio.sleep(0.01)
        recheck(effect.audience)
        running -= 1

    sinks.install(discord_transport=transport)

    async def go():
        await asyncio.gather(sinks.send(effect()), sinks.send(effect()))

    asyncio.run(go())
    assert peak == 2


def test_recheck_catches_a_withdrawal_during_the_transports_wait(source):
    gate = None
    reached = []

    async def transport(arg, recheck):
        reached.append(arg)
        await gate.wait()
        recheck(DM)  # the transport's own last check
        return "written"

    sinks.install(discord_transport=transport)
    evidence = Readable("x", {REF}, OWN, ReadSet({(REF, 0)}))

    async def go():
        nonlocal gate
        gate = asyncio.Event()
        task = asyncio.ensure_future(sinks.send(effect(evidence)))
        await asyncio.sleep(0)
        assert reached  # passed the sink's own check
        source.bump([REF])
        gate.set()
        with pytest.raises(epochs.Stale):
            await task

    asyncio.run(go())


def test_a_hung_transport_blocks_nothing_else(source):
    sent = []

    async def discord_transport(effect, recheck):
        if effect.payload.get("count") == 2:
            await asyncio.Event().wait()
        recheck(effect.audience)
        sent.append(effect)

    sinks.install(discord_transport=discord_transport)

    async def withdrawal():
        async with epochs.admission:
            source.bump([REF])

    async def go():
        hung = asyncio.ensure_future(sinks.send(policy.authorize(
            U1, "reply", DM, {"count": Fixed(2)}, offered=frozenset({"reply"}), effect_id="e2"
        )))
        await asyncio.sleep(0)
        try:
            await asyncio.wait_for(sinks.send(effect()), 1)
            await asyncio.wait_for(withdrawal(), 1)
            assert len(sent) == 1 and source.current(REF) == 1 and not hung.done()
        finally:
            hung.cancel()
            await asyncio.gather(hung, return_exceptions=True)

    asyncio.run(go())
