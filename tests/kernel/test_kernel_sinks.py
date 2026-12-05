import asyncio
import threading
import time

import pytest

from fri.kernel import epochs, policy, sinks
from fri.kernel.audience import Audience
from fri.kernel.evidence import (
    Authorized,
    Fixed,
    Mutation,
    Readable,
    ReadSet,
    SourceRef,
    from_message,
)
from fri.kernel.ids import ConversationId, MessageId, UserId
from fri.kernel.policy import Refused
from fri.kernel.requests import ProviderRequest, assemble

U1, U2 = UserId("1"), UserId("2")
OWN = Audience.own(U1)
DM1 = Audience.dm(U1, ConversationId("private:1"))
PUB = Audience.channel(ConversationId("public:10"), everyone_can_read=True)
REF = SourceRef("message", "9")


def readable(source, audience=OWN):
    """Evidence read at the current epoch of REF."""
    return Readable("what they said", {REF}, audience, ReadSet({(REF, source.current(REF))}))


def build_request(r):
    return assemble(OWN, [Fixed("persona"), r])


def build_effect(r):
    return policy.authorize(
        U1, "reply", DM1, {"text": r}, offered=frozenset({"reply"}), effect_id="e1"
    )


def build_mutation(r):
    return Mutation("note", OWN, {"a": 1}, r.read_set)


@pytest.fixture
def seen():
    seen = {"dispatch": [], "send": [], "entered": [], "commit": []}

    async def dispatch_transport(request, recheck):
        seen["dispatch"].append(request)
        return "response"

    async def discord_transport(effect, recheck):
        seen["send"].append(effect)
        return "receipt"

    async def writer(mutation, in_transaction):
        seen["entered"].append(mutation)
        in_transaction()  # a stale read set aborts here, before any write
        seen["commit"].append(mutation)
        return "committed"

    sinks.install(
        dispatch_transport=dispatch_transport, discord_transport=discord_transport, writer=writer
    )
    return seen


CASES = [
    ("dispatch", sinks.dispatch, build_request, "check_before_dispatch"),
    ("send", sinks.send, build_effect, "check_before_send"),
    ("commit", sinks.commit, build_mutation, "check_in_commit"),
]


@pytest.mark.parametrize("name,sink,build,check", CASES)
def test_fresh_reaches_transport_and_stale_does_not(source, seen, name, sink, build, check):
    out = asyncio.run(sink(build(readable(source))))
    assert len(seen[name]) == 1
    assert (out.value if name == "dispatch" else out) == {
        "dispatch": "response",
        "send": "receipt",
        "commit": "committed",
    }[name]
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
    rs = readable(source)
    with pytest.raises(TypeError):
        asyncio.run(sinks.dispatch(build_effect(rs)))
    with pytest.raises(TypeError):
        asyncio.run(sinks.send(build_mutation(rs)))
    with pytest.raises(TypeError):
        asyncio.run(sinks.commit(build_request(rs)))
    for sink in (sinks.dispatch, sinks.send, sinks.commit):
        with pytest.raises(TypeError):
            asyncio.run(sink("text"))


def test_not_installed_and_install_per_sink():
    for coro in (
        sinks.dispatch(ProviderRequest(OWN, (Fixed("x"),))),
        sinks.send(Authorized("fri", "reply", DM1, {}, ReadSet(), "e")),
        sinks.commit(Mutation("k", OWN)),
    ):
        with pytest.raises(RuntimeError):
            asyncio.run(coro)

    async def noop(*args):
        return "ok"

    sinks.install(discord_transport=noop)  # one sink at a time
    effect = Authorized("fri", "reply", DM1, {}, ReadSet(), "e")
    assert asyncio.run(sinks.send(effect)) == "ok"
    with pytest.raises(RuntimeError):
        asyncio.run(sinks.dispatch(ProviderRequest(OWN, (Fixed("x"),))))
    with pytest.raises(RuntimeError):
        sinks.install(discord_transport=noop)
    with pytest.raises(RuntimeError):  # nothing is installed when any one is refused
        sinks.install(dispatch_transport=noop, discord_transport=noop)
    with pytest.raises(RuntimeError):
        asyncio.run(sinks.dispatch(ProviderRequest(OWN, (Fixed("x"),))))
    sinks.install(dispatch_transport=noop, writer=noop)


# ---- dispatch: reach and the output as evidence


def test_dispatch_refuses_a_hand_built_request_with_evidence_that_may_not_reach(
    source, seen, monkeypatch
):
    dm_evidence = readable(source, DM1)
    forged = ProviderRequest(PUB, (dm_evidence,), ReadSet())  # a caller's read set is ignored
    assert forged.read_set == dm_evidence.read_set
    with pytest.raises(Refused):
        asyncio.run(sinks.dispatch(forged))
    assert not seen["dispatch"]
    monkeypatch.setattr(sinks, "check_dispatch_audience", lambda request: None)  # the mutant
    asyncio.run(sinks.dispatch(forged))
    assert len(seen["dispatch"]) == 1


def test_dispatch_output_is_evidence_with_the_requests_provenance(source, seen):
    evidence = readable(source, DM1)
    request = assemble(DM1, [Fixed("persona"), evidence])
    out = asyncio.run(sinks.dispatch(request))
    assert isinstance(out, Readable) and out.value == "response"
    assert out.sources == {REF} and out.audience == DM1
    assert out.read_set == request.read_set
    # so a reply built from it cannot be authorized for a channel
    with pytest.raises(Refused):
        policy.authorize(
            U1, "reply", PUB, {"text": out}, offered=frozenset({"reply"}), effect_id="e"
        )


def test_from_message_evidence_goes_stale_when_the_message_is_withdrawn(source, seen):
    mid = MessageId("77")

    async def go():
        evidence = from_message("hello", mid, OWN)
        request = assemble(OWN, [evidence])
        source.bump([SourceRef("message", mid)])  # an edit or delete lands before dispatch
        with pytest.raises(epochs.Stale):
            await sinks.dispatch(request)

    asyncio.run(go())
    assert not seen["dispatch"]


# ---- send: reach and destination


def test_send_refuses_evidence_that_may_not_reach_the_target(source, seen, monkeypatch):
    bypass = Authorized("fri", "reply", PUB, {}, ReadSet(audiences={DM1}), "e1")  # built by hand
    with pytest.raises(Refused):
        asyncio.run(sinks.send(bypass))
    assert not seen["send"]
    ok = Authorized("fri", "reply", DM1, {}, ReadSet(audiences={DM1}), "e2")
    assert asyncio.run(sinks.send(ok)) == "receipt"
    monkeypatch.setattr(sinks, "check_audience", lambda effect: None)  # the mutant
    assert asyncio.run(sinks.send(bypass)) == "receipt"


def test_recheck_refuses_a_destination_other_than_the_grant(source, monkeypatch):
    outcomes = []

    async def transport(effect, recheck):
        for destination in (effect.audience, PUB, Audience.dm(U2, ConversationId("private:2"))):
            try:
                recheck(destination)
                outcomes.append("ok")
            except Refused:
                outcomes.append("refused")

    sinks.install(discord_transport=transport)
    effect = Authorized("fri", "reply", DM1, {}, ReadSet(), "e1")
    asyncio.run(sinks.send(effect))
    assert outcomes == ["ok", "refused", "refused"]
    monkeypatch.setattr(sinks, "check_destination", lambda effect, destination: None)
    outcomes.clear()
    asyncio.run(sinks.send(effect))
    assert outcomes == ["ok", "ok", "ok"]


def test_recheck_also_revalidates_epochs(source):
    effect_read = readable(source)

    async def transport(effect, recheck):
        source.bump([REF])  # a withdrawal lands while the transport waits
        recheck(effect.audience)

    sinks.install(discord_transport=transport)
    with pytest.raises(epochs.Stale):
        asyncio.run(sinks.send(build_effect(effect_read)))


# ---- commit


def test_commit_checks_reach_inside_the_transaction(source, seen, monkeypatch):
    narrowing = Mutation("note", DM1, {"a": 1}, ReadSet(audiences={PUB}))
    assert asyncio.run(sinks.commit(narrowing)) == "committed"
    seen["commit"].clear(), seen["entered"].clear()
    widening = Mutation("note", PUB, {"a": 1}, ReadSet(audiences={DM1}))
    with pytest.raises(Refused):
        asyncio.run(sinks.commit(widening))
    assert (
        seen["entered"] == [widening] and not seen["commit"]
    )  # the writer was entered, not written
    monkeypatch.setattr(sinks, "check_commit_audience", lambda mutation: None)  # the mutant
    asyncio.run(sinks.commit(widening))
    assert seen["commit"] == [widening]


def test_commit_refuses_a_writer_that_skips_the_transaction_check(source, seen):
    async def lazy_writer(mutation, in_transaction):
        return "wrote without checking"

    sinks._transport["commit"] = lazy_writer
    hooked = []
    sinks.on_commit.append(lambda m, r: hooked.append(r))
    with pytest.raises(RuntimeError, match="in_transaction"):
        asyncio.run(sinks.commit(Mutation("k", OWN)))
    assert not hooked


def test_on_commit_hook_sees_the_mutation(source, seen):
    got = []
    sinks.on_commit.append(lambda m, receipt: got.append((m.kind, receipt)))
    asyncio.run(sinks.commit(build_mutation(readable(source))))
    assert got == [("note", "committed")]


def test_writer_thread_hops_to_the_loop_for_a_fresh_epoch_read(source):
    rs = readable(source).read_set
    gate = None
    entered, checked = [], []

    async def writer(mutation, in_transaction):
        entered.append(mutation)
        await gate.wait()
        await asyncio.to_thread(in_transaction)  # the writer thread's transaction
        checked.append(mutation)
        return "committed"

    async def go(bump):
        nonlocal gate
        gate = asyncio.Event()
        entered.clear(), checked.clear()
        sinks._transport["commit"] = writer
        task = asyncio.ensure_future(sinks.commit(Mutation("note", OWN, {"a": 1}, rs)))
        await asyncio.sleep(0)  # commit() was called and the writer entered; no check yet
        assert entered and not checked
        if bump:
            source.bump([REF])
        gate.set()
        return await task

    sinks._transport["commit"] = None
    assert asyncio.run(go(bump=False)) == "committed"
    with pytest.raises(epochs.Stale) as e:
        asyncio.run(go(bump=True))
    assert e.value.refs == {REF} and not checked


def test_commit_on_the_loop_thread_with_a_writer_on_the_loop(source, seen):
    rs = readable(source)
    assert asyncio.run(sinks.commit(build_mutation(rs))) == "committed"
    source.bump([REF])
    with pytest.raises(epochs.Stale):
        asyncio.run(sinks.commit(build_mutation(rs)))


def test_commit_completes_while_the_loop_is_busy(source):
    rs = readable(source).read_set
    hopping = threading.Event()

    async def writer(mutation, in_transaction):
        def transaction():
            hopping.set()
            in_transaction()  # blocks this thread until the loop is free

        await asyncio.to_thread(transaction)
        return "committed"

    sinks.install(writer=writer)

    async def go():
        task = asyncio.ensure_future(sinks.commit(Mutation("note", OWN, {}, rs)))
        while not hopping.is_set():
            await asyncio.sleep(0.005)
        time.sleep(0.2)  # the loop is blocked in a sync call; the writer thread is waiting on it
        return await asyncio.wait_for(task, 5)

    assert asyncio.run(go()) == "committed"


def test_commit_aborts_when_the_epoch_read_depends_on_a_lock_the_writer_holds(source, monkeypatch):
    monkeypatch.setattr(sinks, "COMMIT_CHECK_TIMEOUT", 0.3)
    mutex = threading.Lock()
    original = source.current

    def locking_current(ref):
        with mutex:  # an EpochSource that breaks the "never blocks" rule
            return original(ref)

    monkeypatch.setattr(source, "current", locking_current)
    rs = ReadSet({(REF, 0)})
    wrote = []

    async def writer(mutation, in_transaction):
        def transaction():
            with mutex:  # the writer holds it across its transaction
                in_transaction()
                wrote.append(mutation)

        return await asyncio.to_thread(transaction)

    sinks.install(writer=writer)
    started = time.monotonic()
    with pytest.raises(sinks.CheckTimeout) as e:
        asyncio.run(sinks.commit(Mutation("note", OWN, {}, rs)))
    assert time.monotonic() - started < 10
    assert e.value.refs == {REF} and isinstance(e.value, epochs.Stale) and not wrote
