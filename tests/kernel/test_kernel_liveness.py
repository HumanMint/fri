import asyncio

import pytest

from fri.kernel import epochs, sinks
from fri.kernel.audience import Audience
from fri.kernel.evidence import Authorized, Fixed, ReadSet, SourceRef
from fri.kernel.ids import ConversationId, UserId
from fri.kernel.requests import ProviderRequest

U1 = UserId("1")
REF = SourceRef("message", "9")


def request(text="ok", read_set=ReadSet()):
    return ProviderRequest(Audience.own(U1), (Fixed(text),), read_set)


def effect(read_set=ReadSet()):
    audience = Audience.dm(U1, ConversationId("private:1"))
    return Authorized("fri", "reply", audience, {}, read_set, "e1")


@pytest.fixture
def source(monkeypatch):
    source = epochs.MemoryEpochs()
    monkeypatch.setattr(epochs, "_source", source)
    monkeypatch.setattr(sinks, "_transport", dict.fromkeys(("dispatch", "send", "commit")))
    return source


def test_two_sends_overlap(source):
    running = peak = 0

    async def transport(effect, recheck):
        nonlocal running, peak
        running += 1
        peak = max(peak, running)
        await asyncio.sleep(0.01)
        running -= 1

    sinks.install(discord_transport=transport)

    async def go():
        await asyncio.gather(sinks.send(effect()), sinks.send(effect()))

    asyncio.run(go())
    assert peak == 2


@pytest.mark.parametrize("which", ["dispatch", "send"])
def test_recheck_catches_a_withdrawal_during_the_wait(source, which):
    gate = None
    reached = []

    async def transport(arg, recheck):
        reached.append(arg)
        await gate.wait()
        recheck()  # the transport's own last check, just before its write
        return "written"

    sinks.install(dispatch_transport=transport, discord_transport=transport)
    rs = ReadSet({(REF, 0)})

    async def go():
        nonlocal gate
        gate = asyncio.Event()
        sink, arg = (
            (sinks.dispatch, request(read_set=rs))
            if which == "dispatch"
            else (sinks.send, effect(rs))
        )
        task = asyncio.ensure_future(sink(arg))
        await asyncio.sleep(0)
        assert reached  # passed the sink's own check
        source.bump([REF])
        gate.set()
        with pytest.raises(epochs.Stale):
            await task

    asyncio.run(go())


def test_a_hung_transport_blocks_nothing_else(source):
    async def dispatch_transport(request, recheck):
        if request.parts[0].text == "hang":
            await asyncio.Event().wait()
        return "done"

    sent = []

    async def discord_transport(effect, recheck):
        sent.append(effect)

    sinks.install(dispatch_transport=dispatch_transport, discord_transport=discord_transport)

    async def withdrawal():
        async with epochs.admission:
            source.bump([REF])

    async def go():
        hung = asyncio.ensure_future(sinks.dispatch(request("hang")))
        await asyncio.sleep(0)
        try:
            assert await asyncio.wait_for(sinks.dispatch(request("ok")), 1) == "done"
            await asyncio.wait_for(sinks.send(effect()), 1)
            await asyncio.wait_for(withdrawal(), 1)
            assert len(sent) == 1 and source.current(REF) == 1 and not hung.done()
        finally:
            hung.cancel()
            await asyncio.gather(hung, return_exceptions=True)

    asyncio.run(go())


def test_epochs_refuse_other_threads(source):
    epochs.install(source)  # records this thread as the loop's

    async def go():
        with pytest.raises(RuntimeError, match="off the event-loop thread"):
            await asyncio.to_thread(source.bump, [REF])
        with pytest.raises(RuntimeError, match="off the event-loop thread"):
            await asyncio.to_thread(epochs.current, REF)
        assert source.current(REF) == 0

    asyncio.run(go())
