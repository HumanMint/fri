import asyncio
import copy
import dataclasses
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from fri.kernel import epochs, policy, sinks
from fri.kernel.audience import Audience
from fri.kernel.evidence import Authorized as AliasedAuthorized
from fri.kernel.evidence import (
    Fixed,
    Mutation,
    Readable,
    ReadSet,
    SourceRef,
    from_message,
)
from fri.kernel.ids import ChannelId, ConversationId, MessageId, UserId
from fri.kernel.policy import Refused
from fri.kernel.requests import ProviderRequest, assemble

U1, U2 = UserId("1"), UserId("2")
OWN = Audience.own(U1)
DM1 = Audience.dm(U1, ConversationId("private:1"))
PUB = Audience.channel(ConversationId("public:10"), everyone_can_read=True)
REF = SourceRef("message", "9")
CH = ChannelId("10")


def readable(source, audience=OWN):
    """Evidence read at the current epoch of REF."""
    return Readable("what they said", {REF}, audience, ReadSet({(REF, source.current(REF))}))


def build_request(r):
    return assemble(OWN, [Fixed("persona"), r])


def build_effect(r):
    return policy.authorize(
        U1, "reply", DM1, {"content": r}, offered=frozenset({"reply"}), effect_id="e1"
    )


def build_mutation(r):
    return Mutation("note", OWN, {"a": 1}, r.read_set)


@pytest.fixture
def seen():
    seen = {"dispatch": [], "send": [], "entered": [], "commit": []}

    async def dispatch_transport(request, recheck):
        recheck()  # a dispatch transport rechecks right before its provider call
        seen["dispatch"].append(request)
        return "response"

    async def discord_transport(effect, recheck):
        recheck(effect.audience)  # a send transport rechecks its live destination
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


def test_not_installed_and_install_per_sink(source):
    effect = build_effect(readable(source))
    for coro in (
        sinks.dispatch(ProviderRequest(OWN, (Fixed("x"),))),
        sinks.send(effect),
        sinks.commit(Mutation("k", OWN)),
    ):
        with pytest.raises(RuntimeError):
            asyncio.run(coro)

    async def noop(*args):
        return "ok"

    async def send_transport(effect, recheck):
        recheck(effect.audience)
        return "ok"

    sinks.install(discord_transport=send_transport)  # one sink at a time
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
    forged = ProviderRequest(PUB, (dm_evidence,))
    assert forged.read_set == dm_evidence.read_set
    with pytest.raises(Refused):
        asyncio.run(sinks.dispatch(forged))
    assert not seen["dispatch"]
    monkeypatch.setattr(sinks, "check_dispatch_audience", lambda *args: None)  # the mutant
    asyncio.run(sinks.dispatch(forged))
    assert len(seen["dispatch"]) == 1


def test_a_readable_labelled_nowhere_reaches_no_sink(source, seen):
    lost = readable(source, Audience.nowhere())
    for audience in (OWN, DM1, PUB, Audience.server(), Audience.nowhere()):
        with pytest.raises(Refused):
            asyncio.run(sinks.dispatch(ProviderRequest(audience, (lost,))))
        with pytest.raises(Refused):
            policy.check_reach(lost.read_set, audience)
        with pytest.raises(Refused):
            sinks.check_commit_audience(Mutation("note", audience, {"a": 1}, lost.read_set))
    assert not seen["dispatch"]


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
            U1, "reply", PUB, {"content": out}, offered=frozenset({"reply"}), effect_id="e"
        )


def test_from_message_evidence_goes_stale_when_the_message_is_withdrawn(source, seen):
    mid = MessageId("77")

    async def go():
        evidence = from_message("hello", mid, U1, CH, OWN, epochs.fence())
        request = assemble(OWN, [evidence])
        source.bump([SourceRef("message", mid)])  # an edit or delete lands before dispatch
        with pytest.raises(epochs.Stale):
            await sinks.dispatch(request)

    asyncio.run(go())
    assert not seen["dispatch"]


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


def test_dispatch_refuses_a_transport_that_never_rechecked(source):
    async def careless(request, recheck):
        return "called the provider"

    async def checked_then_failed(request, recheck):
        recheck()
        source.bump([REF])
        try:
            recheck()  # the last recheck failed, and the transport swallowed it
        except epochs.Stale:
            pass
        return "called the provider"

    async def good(request, recheck):
        recheck()
        return "ok"

    request = build_request(readable(source))
    for transport in (careless, checked_then_failed):
        sinks._transport["dispatch"] = transport
        with pytest.raises((RuntimeError, epochs.Stale)):
            asyncio.run(sinks.dispatch(request))
    source.bump([REF])
    sinks._transport["dispatch"] = good
    fresh = build_request(readable(source))
    assert asyncio.run(sinks.dispatch(fresh)).value == "ok"
    source.bump([REF])  # the flag was reset at entry: an earlier success never counts
    sinks._transport["dispatch"] = careless
    with pytest.raises(RuntimeError, match="recheck"):
        asyncio.run(sinks.dispatch(build_request(readable(source))))


def test_dispatch_takes_formatted_parts_and_their_sources_are_in_its_read_set(source, seen):
    from fri.kernel import timestamp

    due = Readable(1700000000, {REF}, DM1, ReadSet({(REF, source.current(REF))}))
    request = assemble(DM1, [Fixed("due "), timestamp(due, "F")])
    assert request.read_set == due.read_set
    assert asyncio.run(sinks.dispatch(request)).sources == {REF}
    source.bump([REF])  # the number's source moved: the prompt is stale
    with pytest.raises(epochs.Stale):
        asyncio.run(sinks.dispatch(request))
    with pytest.raises(Refused):  # and a DM's number does not reach a channel prompt
        assemble(PUB, [timestamp(due, "F")])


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
        while not entered:  # commit() was called and the writer entered; no check yet
            await asyncio.sleep(0)
        assert not checked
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


def test_commit_completes_while_the_loop_is_busy(source, monkeypatch):
    rs = readable(source).read_set
    hopping, loop_blocked, queued = (threading.Event() for _ in range(3))
    checks = []
    real_check, real_hop = sinks.check_in_commit, asyncio.run_coroutine_threadsafe

    def timed_check(read_set):
        checks.append(time.monotonic())  # runs on the loop
        real_check(read_set)

    def hop(coro, loop):
        future = real_hop(coro, loop)  # the callback is queued on the (blocked) loop
        queued.set()
        return future

    monkeypatch.setattr(sinks, "check_in_commit", timed_check)
    monkeypatch.setattr(asyncio, "run_coroutine_threadsafe", hop)

    async def writer(mutation, in_transaction):
        def transaction():
            hopping.set()
            loop_blocked.wait(5)  # hop only once the loop is blocked
            in_transaction()  # blocks this thread until the loop is free

        await asyncio.to_thread(transaction)
        return "committed"

    sinks.install(writer=writer)

    async def go():
        task = asyncio.ensure_future(sinks.commit(Mutation("note", OWN, {}, rs)))
        while not hopping.is_set():
            await asyncio.sleep(0.005)
        # the loop blocks in a sync call until the writer thread's hop is queued behind it
        loop_blocked.set()
        assert queued.wait(5), "the hop was never queued"
        blocked_until = time.monotonic()
        assert not checks  # the loop has not run the check: it was blocked
        result = await asyncio.wait_for(task, 5)
        return result, blocked_until

    result, blocked_until = asyncio.run(go())
    assert result == "committed" and len(checks) == 1 and checks[0] >= blocked_until


def test_cancelling_the_caller_does_not_drop_the_commit_hook(source):
    rs = readable(source).read_set
    gate, passed = None, threading.Event()
    hooked = []

    async def writer(mutation, in_transaction):
        in_transaction()  # the check passed
        passed.set()
        await gate.wait()  # ...and the write is still going
        return "committed"

    sinks.install(writer=writer)
    sinks.on_commit.append(lambda m, receipt: hooked.append(receipt))

    async def go():
        nonlocal gate
        gate = asyncio.Event()
        caller = asyncio.ensure_future(sinks.commit(Mutation("note", OWN, {}, rs)))
        while not passed.is_set():
            await asyncio.sleep(0)
        caller.cancel()
        with pytest.raises(asyncio.CancelledError):
            await caller
        gate.set()  # the writer finishes after its caller is gone
        for _ in range(5):
            await asyncio.sleep(0)

    asyncio.run(go())
    assert hooked == ["committed"]


def test_checked_is_reset_for_each_transaction_attempt(source):
    async def retrying_writer(mutation, in_transaction):
        in_transaction()  # the first attempt passed
        source.bump([REF])  # a withdrawal lands
        try:
            in_transaction()  # the retry fails...
        except epochs.Stale:
            pass  # ...and the writer swallows it and returns as if it had checked
        return "committed"

    sinks.install(writer=retrying_writer)
    with pytest.raises(RuntimeError, match="in_transaction"):
        asyncio.run(sinks.commit(Mutation("note", OWN, {}, readable(source).read_set)))


def test_a_raising_hook_never_makes_the_commit_look_failed(source, seen, caplog):
    order, reported = [], []

    def bad(mutation, receipt):
        order.append("bad")
        raise ValueError("hook broke")

    sinks.on_commit.extend([bad, lambda m, r: order.append("after")])
    # no error callbacks: it goes to the log
    with caplog.at_level("ERROR"):
        assert asyncio.run(sinks.commit(Mutation("note", OWN, {}, ReadSet()))) == "committed"
    assert order == ["bad", "after"] and "bad failed (note): ValueError" in caplog.text
    # with callbacks, they get the error; a broken callback doesn't surface either
    sinks.on_commit_errors.extend(
        [lambda m, e: reported.append((m.kind, str(e))), lambda m, e: 1 / 0]
    )
    assert asyncio.run(sinks.commit(Mutation("note", OWN, {}, ReadSet()))) == "committed"
    assert reported == [("note", "hook broke")]
    assert len(seen["commit"]) == 2


DEADLOCK = """
import asyncio, threading, time
from fri.kernel import epochs, sinks
from fri.kernel.audience import Audience
from fri.kernel.evidence import Mutation, ReadSet, SourceRef
from fri.kernel.ids import UserId

REF = SourceRef("message", "9")
sinks.COMMIT_CHECK_TIMEOUT = 0.3
mutex = threading.Lock()

class LockingEpochs(epochs.MemoryEpochs):
    def current(self, ref):
        with mutex:  # an EpochSource that breaks the "never blocks" rule
            return super().current(ref)

async def writer(mutation, in_transaction):
    def transaction():
        with mutex:  # the writer holds it across its transaction
            in_transaction()
    return await asyncio.to_thread(transaction)

async def main():
    epochs.install(LockingEpochs())
    sinks.install(writer=writer)
    mutation = Mutation("note", Audience.own(UserId("1")), {}, ReadSet({(REF, 0)}))
    try:
        await sinks.commit(mutation)
    except sinks.CheckTimeout as e:
        print("aborted", sorted(r.id for r in e.refs))

started = time.monotonic()
asyncio.run(main())
print("seconds", round(time.monotonic() - started, 1))
"""


def test_commit_aborts_when_the_epoch_read_depends_on_a_lock_the_writer_holds():
    # a subprocess with a hard timeout, so a regression fails instead of hanging CI
    src = Path(__file__).resolve().parents[2] / "src"
    out = subprocess.run(
        [sys.executable, "-c", DEADLOCK],
        env={**os.environ, "PYTHONPATH": str(src)},
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert out.returncode == 0, out.stderr
    assert "aborted ['9']" in out.stdout and float(out.stdout.split()[-1]) < 10


def test_dispatch_never_trusts_the_requests_read_set_field(source, seen, monkeypatch):
    dm_evidence = readable(source, DM1)
    forged = ProviderRequest(PUB, (dm_evidence,))
    object.__setattr__(forged, "read_set", ReadSet())  # emptied after construction
    with pytest.raises(Refused):
        asyncio.run(sinks.dispatch(forged))
    stale = ProviderRequest(OWN, (readable(source),))
    object.__setattr__(stale, "read_set", ReadSet())
    source.bump([REF])
    with pytest.raises(epochs.Stale):
        asyncio.run(sinks.dispatch(stale))
    assert not seen["dispatch"]
    for not_a_part in (("raw text",), (Fixed("x"),)):  # a bare content isn't a Part here
        object.__setattr__(stale, "parts", not_a_part)
        with pytest.raises(TypeError):
            asyncio.run(sinks.dispatch(stale))
    for not_a_tuple in ([Fixed("x")], (p for p in [Fixed("x")])):
        object.__setattr__(stale, "parts", not_a_tuple)
        with pytest.raises(TypeError):
            asyncio.run(sinks.dispatch(stale))


def test_a_cancelled_hook_is_a_failed_hook_not_a_cancelled_commit(source, seen):
    order, reported = [], []

    def cancelled(mutation, receipt):
        order.append("cancelled")
        raise asyncio.CancelledError

    sinks.on_commit.extend([cancelled, lambda m, r: order.append("after")])
    sinks.on_commit_errors.append(lambda m, e: reported.append(type(e)))
    assert asyncio.run(sinks.commit(Mutation("note", OWN, {}, ReadSet()))) == "committed"
    assert order == ["cancelled", "after"] and reported == [asyncio.CancelledError]
    assert len(seen["commit"]) == 1


def test_a_failed_hook_is_logged_by_name_and_type_only(source, seen, caplog):
    def leaky(mutation, receipt):
        raise ValueError("CANARY member words")

    sinks.on_commit.append(leaky)
    caught = []
    with caplog.at_level("DEBUG"):
        asyncio.run(sinks.commit(Mutation("note", OWN, {}, ReadSet())))
        sinks.on_commit_errors.extend([lambda m, e: caught.append(e), lambda m, e: 1 / 0])
        asyncio.run(sinks.commit(Mutation("note", OWN, {}, ReadSet())))
    assert "leaky failed" in caplog.text and "ValueError" in caplog.text
    assert "CANARY" not in caplog.text and "Traceback" not in caplog.text
    assert caplog.records[0].exc_info is None and caplog.records[-1].exc_info is None
    assert str(caught[0]) == "CANARY member words"  # the callbacks still get the exception


def test_a_callback_that_reraises_the_cancel_does_not_cancel_the_commit(source, seen, caplog):
    def cancelled(mutation, receipt):
        raise asyncio.CancelledError

    def reraise(mutation, error):
        raise error

    reported = []
    sinks.on_commit.append(cancelled)
    sinks.on_commit_errors.extend([reraise, lambda m, e: reported.append(type(e))])
    with caplog.at_level("ERROR"):
        assert asyncio.run(sinks.commit(Mutation("note", OWN, {}, ReadSet()))) == "committed"
    assert reported == [asyncio.CancelledError]  # the second callback still saw it
    assert "CancelledError" in caplog.text and "Traceback" not in caplog.text


def test_resolving_a_hooks_name_never_raises(source, seen, caplog):
    class Odd:
        def __getattr__(self, name):  # any attribute lookup, `__qualname__` included
            raise RuntimeError("no name")

        def __call__(self, mutation, receipt):
            raise ValueError("boom")

    sinks.on_commit.append(Odd())
    with caplog.at_level("ERROR"):
        assert asyncio.run(sinks.commit(Mutation("note", OWN, {}, ReadSet()))) == "committed"
    assert "<hook> failed (note): ValueError" in caplog.text
