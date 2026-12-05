import asyncio
import dataclasses
import enum
from types import MappingProxyType

import pytest

from fri.kernel import epochs, join, map_n
from fri.kernel.audience import Audience
from fri.kernel.evidence import (
    Authorized,
    Fixed,
    Mutation,
    Readable,
    ReadSet,
    SourceRef,
    freeze,
    from_message,
    seal,
    synthetic,
)
from fri.kernel.ids import ChannelId, ConversationId, MessageId, UserId

U1, U2 = UserId("1"), UserId("2")
AUD = Audience.own(U1)
DM2 = Audience.dm(U2, ConversationId("private:2"))
M1, M2 = SourceRef("message", "1"), SourceRef("message", "2")


def rd(value, ref=M1, audience=AUD, epoch=0):
    return Readable(value, {ref}, audience, ReadSet({(ref, epoch)}))


def test_source_kind_is_fixed():
    with pytest.raises(ValueError):
        SourceRef("rumor", "1")


def test_read_set_union_and_refs():
    a, b = ReadSet({(M1, 0)}), ReadSet({(M2, 3)})
    assert (a | b).refs == {M1, M2}
    assert (a | b).pairs == {(M1, 0), (M2, 3)}
    assert isinstance(a.pairs, frozenset)


def test_read_set_carries_audiences():
    a, b = ReadSet({(M1, 0)}, {AUD}), ReadSet({(M2, 1)}, {DM2})
    assert (a | b).audiences == {AUD, DM2}
    assert ReadSet().audiences == frozenset()


def test_readable_contributes_its_own_audience_only():
    shared = Audience.shared(U1)
    r = rd("note", audience=shared)
    assert r.read_set.audiences == {shared} and r.read_set.pairs == {(M1, 0)}
    both = ReadSet.of([r, rd("x", M2)])
    assert both.audiences == {shared, AUD} and both.refs == {M1, M2}
    assert ReadSet.of([]) == ReadSet()


def test_a_source_missing_from_the_read_set_is_refused():
    with pytest.raises(ValueError, match="missing"):
        Readable("x", {M1}, AUD, ReadSet())
    with pytest.raises(ValueError):
        Readable("x", {M1, M2}, AUD, ReadSet({(M1, 0)}))
    assert Readable("x", set(), AUD, ReadSet()).sources == frozenset()


def test_frozen_fields():
    objs = [
        SourceRef("note", "1"),
        ReadSet(),
        rd("x"),
        Fixed("persona"),
        Authorized("a", "reply", AUD, {"k": 1}, ReadSet(), "e"),
        Mutation("k", AUD, {"a": 1}),
    ]
    for obj in objs:
        field = dataclasses.fields(obj)[0].name
        with pytest.raises(dataclasses.FrozenInstanceError):
            setattr(obj, field, None)


def test_nested_containers_are_immutable():
    payload = {"list": [1, {"deep": [2]}], "set": {1}, "raw": bytearray(b"ab")}
    for obj in (
        Authorized("a", "reply", AUD, payload, ReadSet(), "e").payload,
        Mutation("k", AUD, payload).payload,
        rd(payload).value,
    ):
        assert isinstance(obj, MappingProxyType)
        with pytest.raises(TypeError):
            obj["new"] = 1
        assert isinstance(obj["list"], tuple) and isinstance(obj["set"], frozenset)
        with pytest.raises(TypeError):
            obj["list"][1]["deep"] = 0
        assert isinstance(obj["list"][1]["deep"], tuple)
        assert type(obj["raw"]) is bytes  # a bytearray can't be mutated through the frozen copy
    payload["list"].append(3)  # the caller's own dict is untouched and not shared
    m = Mutation("k", AUD, payload)
    payload["list"].append(4)
    assert m.payload["list"][-1] == 3


def test_unknown_mutable_leaves_and_non_str_keys_are_refused():
    class Box:
        pass

    for bad in (Box(), {"a": Box()}, [Box()], object(), {1: "x"}):
        with pytest.raises(TypeError):
            freeze(bad)
    with pytest.raises(TypeError):
        Mutation("k", AUD, {"a": Box()})


def test_handles_are_a_tuple_outside_equality():
    live = object()
    a = Authorized("a", "reply", AUD, {}, ReadSet(), "e", handles=[live])
    b = Authorized("a", "reply", AUD, {}, ReadSet(), "e")
    assert a.handles == (live,) and a == b


class Color(enum.Enum):
    RED = "red"


def test_seal_collects_provenance_and_stores_values():
    r = rd("member words")
    frozen, read_set = seal(
        {
            "text": r,
            "label": Fixed("ok"),
            "who": U1,
            "n": 3,
            "ok": True,
            "x": None,
            "c": Color.RED,
            "list": [r, 1],
            "nested": {"deep": (Fixed("a"),)},
        }  # fmt: skip
    )
    assert frozen["text"] == "member words" and frozen["label"] == "ok"
    assert frozen["list"] == ("member words", 1) and frozen["nested"]["deep"] == ("a",)
    assert isinstance(frozen, MappingProxyType)
    assert read_set == r.read_set
    assert seal({"a": 1})[1] == ReadSet()  # nothing readable, nothing to fence


def test_seal_refuses_a_plain_str_and_unknown_leaves():
    for bad in ({"text": "plain"}, {"a": ["plain"]}, {"a": {"b": b"raw"}}, {"a": object()}):
        with pytest.raises(TypeError):
            seal(bad)
    with pytest.raises(TypeError):
        seal({1: Fixed("x")})  # keys are str
    with pytest.raises(TypeError):
        seal([Fixed("x")])


def test_map_keeps_the_parent_provenance():
    r = rd("  a b ", audience=Audience.shared(U1))
    m = r.map(str.strip)
    assert m.value == "a b" and m.sources == r.sources
    assert m.read_set == r.read_set and m.audience == r.audience
    assert r.map(lambda v: {"k": [v]}).value["k"] == ("  a b ",)  # the result is frozen too


def test_map_n_unions_provenance_and_passes_values_only():
    a, b = rd("x", M1, epoch=2), rd("y", M2, audience=DM2, epoch=5)
    seen = []

    def fn(*values):
        seen.append(values)
        return "-".join(str(v) for v in values)

    out = map_n(fn, a, Fixed("f"), b, 7, U1)
    assert seen == [("x", "f", "y", 7, U1)]
    assert not any(isinstance(v, (Readable, Fixed)) for v in seen[0])
    assert isinstance(out, Readable) and out.value == "x-f-y-7-1"
    assert out.sources == {M1, M2} and out.read_set.pairs == {(M1, 2), (M2, 5)}
    assert out.read_set.audiences == {AUD, DM2}  # every parent's audience stays in the read set
    assert out.audience == AUD  # the first Readable's
    with pytest.raises(ValueError, match="at least one Readable"):
        map_n(lambda *v: "".join(v), Fixed("a"), Fixed("b"))  # no Fixed minted from anywhere
    with pytest.raises(TypeError):
        map_n(lambda v, w: v, rd("x"), "plain")
    with pytest.raises(TypeError):
        Fixed(3)  # Fixed holds text or bytes


def test_bytes_leaves():
    data = rd(b"\x89PNG")
    frozen, read_set = seal({"file": data, "pad": Fixed(b"\x00")})
    assert frozen["file"] == b"\x89PNG" and frozen["pad"] == b"\x00" and read_set == data.read_set
    for raw in (b"raw", bytearray(b"raw")):
        with pytest.raises(TypeError):
            seal({"file": raw})
    assert data.map(lambda v: v[:1]).value == b"\x89"
    assert join(Fixed(b"a"), rd(b"b")).value == b"ab"
    with pytest.raises(TypeError):
        join(Fixed(b"a"), Fixed("b"))


def test_join():
    assert join(Fixed("a"), 1) == Fixed("a1")  # the all-Fixed path stays in the kernel
    out = join(Fixed("hi "), rd("sam", M1), Fixed(" #"), 3, U2)
    assert out.value == "hi sam #32" and out.read_set.refs == {M1}
    assert join(Fixed("a"), 1, Color.RED, None) == Fixed("a1redNone")
    with pytest.raises(TypeError):
        join(rd({"not": "text"}))


def test_synthetic_is_identifiable_and_fresh():
    a, b = synthetic("x", AUD), synthetic("x", AUD)
    (ref,) = a.sources
    assert ref.kind == "synthetic" and a.sources != b.sources
    assert a.read_set.pairs == {(ref, 0)} and a.audience == AUD


def test_from_message_reads_its_own_epoch(source):
    mid = MessageId("55")
    ref = SourceRef("message", mid)

    async def go():
        before = from_message("hi", mid, AUD, epochs.fence(ref))
        source.bump([ref])
        after = from_message("hi", mid, AUD, epochs.fence(ref))
        return before, after

    before, after = asyncio.run(go())
    assert before.read_set.pairs == {(ref, 0)} and after.read_set.pairs == {(ref, 1)}
    assert before.sources == {ref} and before.audience == AUD


def test_from_message_off_the_loop_thread_raises():
    async def go():
        fence = epochs.fence(SourceRef("message", "55"))
        with pytest.raises(RuntimeError, match="off the event-loop thread"):
            await asyncio.to_thread(from_message, "hi", MessageId("55"), AUD, fence)

    asyncio.run(go())


def test_a_fetch_by_id_with_an_edit_in_between_is_refused_at_wrap(source):
    mid = MessageId("55")
    ref = SourceRef("message", mid)

    async def go():
        fence = epochs.fence(ref)  # before the await
        await asyncio.sleep(0)  # the fetch is in flight
        source.bump([ref])  # the edit event lands
        with pytest.raises(epochs.FenceMoved) as e:
            from_message("old content", mid, AUD, fence)
        assert isinstance(e.value, epochs.Stale) and e.value.refs == {ref}
        retry = from_message("new content", mid, AUD, epochs.fence(ref))  # the caller retries
        assert retry.read_set.pairs == {(ref, 1)}
        with pytest.raises(ValueError):
            from_message("x", MessageId("56"), AUD, fence)  # a fence for another message

    asyncio.run(go())


def test_a_scan_is_fenced_by_the_channels_change_counter(source):
    chan = ChannelId("10")
    m1, m2 = MessageId("1"), MessageId("2")
    r1, r2 = SourceRef("message", m1), SourceRef("message", m2)

    async def go():
        held = epochs.fence_scan(chan)
        epochs.channel_changed(chan)  # an unrelated edit while the scan was in flight
        with pytest.raises(epochs.FenceMoved):
            from_message("a", m1, AUD, held)
        assert epochs.fence_scan(ChannelId("11")) == epochs.fence_scan(ChannelId("11"))
        # a scan that completes cleanly: only the messages' own pairs are carried
        held = epochs.fence_scan(chan)
        wrapped = [from_message("a", m1, AUD, held), from_message("b", m2, AUD, held)]
        assert [w.read_set.pairs for w in wrapped] == [{(r1, 0)}, {(r2, 0)}]
        assert all(len(w.read_set.refs) == 1 for w in wrapped)
        # an unrelated edit after the scan does not touch it
        epochs.channel_changed(chan)
        epochs.validate(wrapped[0].read_set)
        # an edit of a scanned message after the scan is stale
        source.bump([r2])
        epochs.validate(wrapped[0].read_set)
        with pytest.raises(epochs.Stale):
            epochs.validate(wrapped[1].read_set)

    asyncio.run(go())


def test_fence_functions_need_the_loop_thread(source):
    async def go():
        for call in (
            lambda: epochs.fence(SourceRef("message", "1")),
            lambda: epochs.fence_scan(ChannelId("1")),
            lambda: epochs.channel_changed(ChannelId("1")),
        ):
            with pytest.raises(RuntimeError, match="off the event-loop thread"):
                await asyncio.to_thread(call)

    asyncio.run(go())


def test_scalars_must_be_exact_types():
    class Str(str):
        pass

    class Int(int):
        pass

    for bad in (Str("x"), Int(1), {"a": Str("x")}, [Int(1)]):
        with pytest.raises(TypeError):
            freeze(bad)
    assert freeze(UserId("1")) == "1"  # IDs are the one allowed subclass


def test_enum_values_must_be_scalars():
    class Good(enum.Enum):
        A = 1

    class Bad(enum.Enum):
        A = [1]

    assert freeze(Good.A) is Good.A
    for bad in (Bad.A, enum.Enum("Dyn", {"X": ["mutable"]}).X):
        with pytest.raises(TypeError):
            freeze(bad)
        with pytest.raises(TypeError):
            seal({"c": bad})


def test_payload_keys_are_short_identifiers_or_ids():
    r = rd("x")
    seal({"text": r, UserId("123"): Fixed("v"), "a_1": 1})
    for bad in ("Text", "1a", "has space", "x" * 41, "", "ünï", "a-b"):
        with pytest.raises(TypeError):
            seal({bad: Fixed("v")})
    seal({"x" * 40: Fixed("v")})  # the longest allowed
    # a dynamic key is a value: a list of pairs
    seal({"pairs": [{"key": r, "value": Fixed("v")}]})
    # keys inside a Readable's value are that Readable's business
    assert seal({"t": rd({"Any Key": 1})})[0]["t"]["Any Key"] == 1
