import asyncio
import threading
import time

import pytest

from fri.kernel import epochs, sinks
from fri.kernel.audience import Audience
from fri.kernel.evidence import Authorized, Fixed, Mutation, Readable, ReadSet, SourceRef
from fri.kernel.ids import ConversationId, UserId
from fri.kernel.policy import Refused
from fri.kernel.requests import ProviderRequest, assemble

U1, U2 = UserId("1"), UserId("2")
DM1, DM2 = ConversationId("private:1"), ConversationId("private:2")
REF = SourceRef("message", "9")


@pytest.fixture
def world(monkeypatch):
    source = epochs.MemoryEpochs()
    monkeypatch.setattr(epochs, "_source", source)
    seen = {"dispatch": [], "send": [], "commit": []}

    async def dispatch_transport(request, recheck):
        seen["dispatch"].append(request)
        return "response"

    async def discord_transport(effect, recheck):
        seen["send"].append(effect)
        return "receipt"

    async def writer(mutation, in_transaction):
        in_transaction()  # a stale read set aborts here, before any write
        seen["commit"].append(mutation)
        return "committed"

    monkeypatch.setattr(sinks, "_transport", dict.fromkeys(("dispatch", "send", "commit")))
    monkeypatch.setattr(sinks, "on_commit", [])
    sinks.install(
        dispatch_transport=dispatch_transport, discord_transport=discord_transport, writer=writer
    )
    return source, seen


def fresh(source):
    return ReadSet({(REF, source.current(REF))})


def request(read_set):
    return ProviderRequest(Audience.own(U1), (Fixed("x"),), read_set)


def effect(read_set):
    return Authorized("fri", "reply", Audience.dm(U1, DM1), {}, read_set, "e1")


def mutation(read_set):
    return Mutation("note", {"a": 1}, read_set)


CASES = [
    ("dispatch", sinks.dispatch, request, "check_before_dispatch", "response"),
    ("send", sinks.send, effect, "check_before_send", "receipt"),
    ("commit", sinks.commit, mutation, "check_in_commit", "committed"),
]


@pytest.mark.parametrize("name,sink,build,check,result", CASES)
def test_fresh_reaches_transport_and_stale_does_not(world, name, sink, build, check, result):
    source, seen = world
    assert asyncio.run(sink(build(fresh(source)))) == result
    assert len(seen[name]) == 1
    stale = fresh(source)
    source.bump([REF])
    with pytest.raises(epochs.Stale) as e:
        asyncio.run(sink(build(stale)))
    assert e.value.refs == {REF}
    assert len(seen[name]) == 1


@pytest.mark.parametrize("name,sink,build,check,result", CASES)
def test_patching_one_check_lets_only_that_sink_through(
    world, monkeypatch, name, sink, build, check, result
):
    source, seen = world
    stale = fresh(source)
    source.bump([REF])
    monkeypatch.setattr(sinks, check, lambda *args: None)
    assert asyncio.run(sink(build(stale))) == result
    for other_name, other_sink, other_build, _, _ in CASES:
        if other_name != name:
            with pytest.raises(epochs.Stale):
                asyncio.run(other_sink(other_build(stale)))


def test_wrong_types_are_refused(world):
    source, _ = world
    rs = fresh(source)
    with pytest.raises(TypeError):
        asyncio.run(sinks.dispatch(effect(rs)))
    with pytest.raises(TypeError):
        asyncio.run(sinks.send(mutation(rs)))
    with pytest.raises(TypeError):
        asyncio.run(sinks.commit(request(rs)))
    with pytest.raises(TypeError):
        asyncio.run(sinks.commit("text"))


def test_not_installed_and_install_per_sink(monkeypatch):
    monkeypatch.setattr(sinks, "_transport", dict.fromkeys(("dispatch", "send", "commit")))
    for coro in (
        sinks.dispatch(request(ReadSet())),
        sinks.send(effect(ReadSet())),
        sinks.commit(mutation(ReadSet())),
    ):
        with pytest.raises(RuntimeError):
            asyncio.run(coro)

    async def noop(*args):
        return "ok"

    sinks.install(discord_transport=noop)  # one sink at a time
    assert asyncio.run(sinks.send(effect(ReadSet()))) == "ok"
    with pytest.raises(RuntimeError):
        asyncio.run(sinks.dispatch(request(ReadSet())))
    with pytest.raises(RuntimeError):
        sinks.install(discord_transport=noop)
    with pytest.raises(RuntimeError):  # nothing is installed when any one is refused
        sinks.install(dispatch_transport=noop, discord_transport=noop)
    with pytest.raises(RuntimeError):
        asyncio.run(sinks.dispatch(request(ReadSet())))
    sinks.install(dispatch_transport=noop, writer=noop)


def test_on_commit_hook_sees_the_mutation(world):
    source, _ = world
    got = []
    sinks.on_commit.append(lambda m, receipt: got.append((m.kind, receipt)))
    asyncio.run(sinks.commit(mutation(fresh(source))))
    assert got == [("note", "committed")]


def test_assemble_unions_read_sets_and_checks_audience():
    ref2 = SourceRef("turn", "5")
    target = Audience.dm(U1, DM1)
    a = Readable("a", {REF}, Audience.own(U1), ReadSet({(REF, 1)}))
    b = Readable("b", {ref2}, Audience.dm(U1, DM1), ReadSet({(ref2, 2)}))
    req = assemble(target, [Fixed("persona"), a, b])
    assert req.read_set.pairs == {(REF, 1), (ref2, 2)}
    assert req.parts == (Fixed("persona"), a, b) and isinstance(req.parts, tuple)
    with pytest.raises(ValueError):
        assemble(Audience.dm(U2, DM2), [a, b])  # another member's DM
    with pytest.raises(ValueError):
        assemble(Audience.channel(ConversationId("public:3"), everyone_can_read=True), [b])
    with pytest.raises(TypeError):
        assemble(target, ["raw text"])


def test_send_refuses_evidence_that_may_not_reach_the_target(world, monkeypatch):
    source, seen = world
    dm = Audience.dm(U1, DM1)
    chan = Audience.channel(ConversationId("public:7"), everyone_can_read=True)
    bypass = Authorized("fri", "reply", chan, {}, ReadSet(audiences={dm}), "e1")  # built by hand
    with pytest.raises(Refused):
        asyncio.run(sinks.send(bypass))
    assert not seen["send"]
    ok = Authorized("fri", "reply", dm, {}, ReadSet(audiences={dm}), "e2")
    assert asyncio.run(sinks.send(ok)) == "receipt"
    monkeypatch.setattr(sinks, "check_audience", lambda effect: None)  # the mutant
    assert asyncio.run(sinks.send(bypass)) == "receipt"


def test_commit_check_reads_live_epochs_from_the_writer_thread(world):
    source, _ = world
    rs = fresh(source)
    gate = None

    async def writer(mutation, in_transaction):
        await gate.wait()
        await asyncio.to_thread(in_transaction)  # the writer thread's transaction
        return "committed"

    async def go(bump):
        nonlocal gate
        gate = asyncio.Event()
        sinks._transport["commit"] = writer
        task = asyncio.ensure_future(sinks.commit(mutation(rs)))
        await asyncio.sleep(0)  # commit() was called; the transaction has not run yet
        if bump:
            source.bump([REF])
        gate.set()
        return await task

    assert asyncio.run(go(bump=False)) == "committed"
    with pytest.raises(epochs.Stale) as e:
        asyncio.run(go(bump=True))
    assert e.value.refs == {REF}


def test_commit_check_on_the_loop_thread_with_a_loop_writer(world):
    source, _ = world
    rs = fresh(source)
    assert asyncio.run(sinks.commit(mutation(rs))) == "committed"
    source.bump([REF])
    with pytest.raises(epochs.Stale):
        asyncio.run(sinks.commit(mutation(rs)))


def test_commit_completes_while_the_loop_is_busy(world):
    source, _ = world
    rs = fresh(source)
    hopping = threading.Event()

    async def writer(mutation, in_transaction):
        def transaction():
            hopping.set()
            in_transaction()  # blocks this thread until the loop is free

        await asyncio.to_thread(transaction)
        return "committed"

    sinks._transport["commit"] = writer

    async def go():
        task = asyncio.ensure_future(sinks.commit(mutation(rs)))
        while not hopping.is_set():
            await asyncio.sleep(0.005)
        time.sleep(0.2)  # the loop is blocked in a sync call; the writer thread is waiting on it
        return await asyncio.wait_for(task, 5)

    assert asyncio.run(go()) == "committed"
