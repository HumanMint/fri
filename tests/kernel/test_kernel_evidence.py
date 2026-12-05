import asyncio
import copy
import dataclasses
import enum
from types import MappingProxyType

import pytest

from fri.kernel import epochs, join, map_n
from fri.kernel.audience import Audience
from fri.kernel.evidence import (
    Authorized,
    Fixed,
    Formatted,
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
from fri.kernel.keys import KEY_NAMES
from fri.kernel.policy import Refused, authorize, verify

U1, U2 = UserId("1"), UserId("2")
AUD = Audience.own(U1)
DM2 = Audience.dm(U2, ConversationId("private:2"))
M1, M2 = SourceRef("message", "1"), SourceRef("message", "2")
CHAN = ChannelId("11")
CHANNEL = Audience.channel(ConversationId("public:11"), everyone_can_read=True)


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
    frozen, read_set, paths = seal(
        {
            "content": r,
            "label": Fixed("ok"),
            "target": U1,
            "count": Fixed(3),
            "flag": True,
            "nested": {"key": None, "value": Color.RED},
            "items": [r, Fixed(1.5)],
        }  # fmt: skip
    )
    assert frozen["content"] == "member words" and frozen["label"] == "ok"
    assert frozen["items"] == ("member words", 1.5) and frozen["count"] == 3
    assert isinstance(frozen, MappingProxyType)
    assert read_set == r.read_set
    assert paths == {("content",), ("items", 0)}  # the Readable leaves, nothing else
    assert seal({"count": Fixed(1)})[1:] == (ReadSet(), frozenset())


def test_seal_refuses_a_plain_str_a_bare_number_and_unknown_leaves():
    for bad in (
        {"content": "plain"},
        {"items": ["plain"]},
        {"file": b"raw"},
        {"count": 3},  # a number has provenance too
        {"count": 1.5},
        {"items": [1]},
        {"count": {1, 2}},
        {"label": object()},
    ):
        with pytest.raises(TypeError):
            seal(bad)
    with pytest.raises(TypeError):
        seal({1: Fixed("x")})  # keys are str
    with pytest.raises(TypeError):
        seal([Fixed("x")])


def test_a_readable_number_is_a_leaf_and_an_id_is_a_leaf_with_no_provenance():
    n = rd(3)
    frozen, read_set, paths = seal({"count": n, "target": U2, "items": [U1, n]})
    assert frozen["count"] == 3 and frozen["target"] == U2 and read_set == n.read_set
    assert paths == {("count",), ("items", 1)}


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

    out = map_n(fn, a, Fixed("f"), b, Fixed(7), Color.RED, True, None)
    assert seen == [("x", "f", "y", 7, Color.RED, True, None)]
    assert not any(isinstance(v, (Readable, Fixed)) for v in seen[0])
    assert isinstance(out, Readable) and out.value == "x-f-y-7-Color.RED-True-None"
    assert out.sources == {M1, M2} and out.read_set.pairs == {(M1, 2), (M2, 5)}
    assert out.read_set.audiences == {AUD, DM2}  # every parent's audience stays in the read set
    assert out.audience == AUD  # the first Readable's
    with pytest.raises(ValueError, match="at least one Readable"):
        map_n(lambda *v: "".join(v), Fixed("a"), Fixed("b"))  # no Fixed minted from anywhere
    for bad in ("plain", 3, 1.5, U1):  # a bare str, number or ID is no part
        with pytest.raises(TypeError):
            map_n(lambda v, w: v, rd("x"), bad)


def test_bytes_leaves():
    data = rd(b"\x89PNG")
    frozen, read_set, _ = seal({"file": data, "label": Fixed(b"\x00")})
    assert frozen["file"] == b"\x89PNG" and frozen["label"] == b"\x00" and read_set == data.read_set
    for raw in (b"raw", bytearray(b"raw")):
        with pytest.raises(TypeError):
            seal({"file": raw})
    assert data.map(lambda v: v[:1]).value == b"\x89"
    assert join(Fixed(b"a"), rd(b"b")).value == b"ab"
    with pytest.raises(TypeError):
        join(Fixed(b"a"), Fixed("b"))


def test_join():
    assert join(Fixed("a"), Fixed(1)) == Fixed("a1")  # the all-Fixed path stays in the kernel
    out = join(Fixed("hi "), rd("sam", M1), Fixed(" #"), rd(3, M2))
    assert out.value == "hi sam #3" and out.read_set.refs == {M1, M2}
    assert join(Fixed("a"), Fixed(1.5), Color.RED) == Fixed("a1.5red")
    for bad in (1, 1.5, U1, True, None, "plain"):  # no bare number, ID, bool, None or str
        with pytest.raises(TypeError):
            join(Fixed("a"), bad)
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
        before = from_message("hi", mid, U1, CHAN, AUD, epochs.fence())
        source.bump([ref])
        after = from_message("hi", mid, U1, CHAN, AUD, epochs.fence())
        return before, after

    before, after = asyncio.run(go())
    me, ch = SourceRef("member", "1"), SourceRef("channel", "11")
    assert before.read_set.pairs == {(ref, 0), (me, 0), (ch, 0)}
    assert after.read_set.pairs == {(ref, 1), (me, 0), (ch, 0)}
    assert before.sources == {ref, me, ch} and before.audience == AUD


def test_from_message_off_the_loop_thread_raises():
    async def go():
        fence = epochs.fence()
        with pytest.raises(RuntimeError, match="off the event-loop thread"):
            await asyncio.to_thread(from_message, "hi", MessageId("55"), U1, CHAN, AUD, fence)

    asyncio.run(go())


def test_fence_functions_need_the_loop_thread(source):
    async def go():
        for call in (
            epochs.fence,
            lambda: epochs.check_fence(epochs.Fence(0), []),
            lambda: source.sequence(),
            lambda: source.last_bump(SourceRef("message", "1")),
        ):
            with pytest.raises(RuntimeError, match="off the event-loop thread"):
                await asyncio.to_thread(call)

    asyncio.run(go())


def test_fixed_needs_exact_text_bytes_or_a_number():
    class Str(str):
        pass

    class Int(int):
        pass

    for bad in (Str("x"), Int(3), True, None, bytearray(b"x")):
        with pytest.raises(TypeError):
            Fixed(bad)
    assert Fixed("a").text == "a" and Fixed(b"a").text == b"a"
    assert Fixed(3).text == 3 and Fixed(1.5).text == 1.5


def test_an_enum_member_with_added_state_or_a_mixin_is_refused():
    class Color(enum.Enum):
        RED = "red"

    class Mixed(str, enum.Enum):
        A = "a"

    class Level(enum.IntEnum):
        ONE = 1

    assert freeze(Color.RED) is Color.RED
    for bad in (Mixed.A, Level.ONE):
        with pytest.raises(TypeError):
            freeze(bad)
    Color.RED.note = "attached after the fact"
    try:
        with pytest.raises(TypeError):
            freeze(Color.RED)
        with pytest.raises(TypeError):
            seal({"c": Color.RED})
    finally:
        del Color.RED.note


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


def test_payload_keys_are_listed():
    r = rd("x")
    seal({"content": r, "count": Fixed(1), "key": Fixed("v")})
    for bad in ("Text", "1a", "has space", "x" * 41, "", "ünï", "a-b", "unlisted", "zzz"):
        with pytest.raises(TypeError):
            seal({bad: Fixed("v")})  # a short identifier is not enough: it must be listed
    with pytest.raises(TypeError):
        seal({UserId("123"): Fixed("v")})  # an ID is never a key
    assert all(k.isidentifier() for k in KEY_NAMES) and "content" in KEY_NAMES
    # a dynamic key is a value: a list of pairs
    seal({"pairs": [{"key": r, "value": Fixed("v")}]})
    # keys inside a Readable's value are that Readable's business
    assert seal({"content": rd({"Any Key": 1})})[0]["content"]["Any Key"] == 1


# ---- numbers, IDs and formatters (C-2)


def test_now_and_compute_make_fixed_numbers():
    from fri.kernel import compute, now

    t = now()
    assert isinstance(t, Fixed) and type(t.text) is float and t.text > 1e9
    assert compute(lambda a, b: a + b, Fixed(100), Fixed(60)) == Fixed(160)
    assert compute(lambda: 5) == Fixed(5)
    for bad in (rd(1), 1, "1", Formatted("x", frozenset(), ReadSet())):
        with pytest.raises(TypeError):
            compute(lambda a: a, bad)  # only Fixed in: nothing evidence-derived comes out
    with pytest.raises(TypeError):
        compute(lambda a: a > 1, Fixed(2))  # a bool is not a Fixed


def test_mention_of_an_id_and_of_a_readable_id():
    from fri.kernel import mention

    assert mention(U1) == Formatted("<@1>", frozenset(), ReadSet())
    assert mention(ChannelId("11")).text == "<#11>"
    parsed = rd("42").map(UserId)  # an ID parsed from evidence stays evidence
    out = mention(parsed)
    assert isinstance(out, Formatted) and out.text == "<@42>"
    assert out.sources == parsed.sources and out.read_set == parsed.read_set
    for bad in ("42", 42, MessageId("1"), rd("42"), rd(42), Fixed("<@1>")):
        with pytest.raises(TypeError):
            mention(bad)


def test_timestamp_of_a_fixed_or_readable_number():
    from fri.kernel import timestamp

    assert timestamp(Fixed(1700000000), "F") == Formatted(
        "<t:1700000000:F>", frozenset(), ReadSet()
    )
    assert timestamp(Fixed(1700000000.9), "R").text == "<t:1700000000:R>"
    due = rd(1700000000, M2, epoch=4)
    out = timestamp(due, "t")
    assert isinstance(out, Formatted) and out.text == "<t:1700000000:t>"
    assert out.sources == due.sources and out.read_set == due.read_set
    for style in "tTdDfFR":
        timestamp(Fixed(1), style)
    for bad in ("", "x", "FF", "tT", None, 1):
        with pytest.raises(ValueError):
            timestamp(Fixed(1), bad)

    class Lookalike:
        text = 5  # has a `text` but is not a Fixed

    for bad in (
        Lookalike(),
        Fixed("1"),
        Fixed(b"1"),
        rd("1"),
        rd(True),
        1,
        Fixed(float("nan")),
        Fixed(float("inf")),
    ):
        with pytest.raises(TypeError):
            timestamp(bad, "F")


def test_formatted_is_checked_like_evidence():
    with pytest.raises(TypeError):
        Formatted(b"x", frozenset(), ReadSet())
    with pytest.raises(ValueError, match="missing"):
        Formatted("x", {M1}, ReadSet())
    with pytest.raises(dataclasses.FrozenInstanceError):
        Formatted("x", frozenset(), ReadSet()).text = "y"


def test_a_timestamp_of_a_readable_number_goes_stale_and_is_refused_by_reach(source):
    from fri.kernel import timestamp

    ref = SourceRef("message", "9")
    due = Readable(1700000000, {ref}, DM2, ReadSet({(ref, 0)}))
    out = timestamp(due, "F")
    epochs.validate(out.read_set)
    assert out.read_set.audiences == {DM2}  # it keeps where the number may go
    source.bump([ref])
    with pytest.raises(epochs.Stale):
        epochs.validate(out.read_set)
    with pytest.raises(Refused):  # a DM's number does not reach a channel
        authorize(
            U1, "reply", CHANNEL, {"content": out}, offered=frozenset({"reply"}), effect_id="e"
        )


def test_join_result_type_follows_its_parts():
    from fri.kernel import mention, timestamp

    due = rd(1700000000, M2)
    stamp = timestamp(due, "F")
    out = join(Fixed("due "), stamp)
    assert isinstance(out, Formatted) and out.text == "due <t:1700000000:F>"
    assert out.sources == due.sources and out.read_set == due.read_set
    assert join(Fixed("hi "), mention(U1)) == Formatted("hi <@1>", frozenset(), ReadSet())
    mixed = join(Fixed("a "), stamp, rd("text", M1))  # a Readable part makes it a Readable
    assert isinstance(mixed, Readable) and mixed.value == "a <t:1700000000:F>text"
    assert mixed.sources == {M1, M2} and mixed.read_set.pairs == {(M1, 0), (M2, 0)}
    assert isinstance(join(Fixed("a"), Fixed(1)), Fixed)
    # map_n takes a Formatted part (its text) and always gives a Readable
    got = map_n(lambda a, b: a + b, rd("x", M1), stamp)
    assert (
        isinstance(got, Readable) and got.value == "x<t:1700000000:F>" and got.sources == {M1, M2}
    )


def test_an_id_is_not_text_a_number_is_not_text():
    from fri.kernel import mention

    for bad in (U1, MessageId("1"), 3, 1.5):
        with pytest.raises(TypeError):
            join(Fixed("a"), bad)
        with pytest.raises(TypeError):
            map_n(lambda a, b: a, rd("x"), bad)
    assert join(Fixed("to "), mention(U1)).text == "to <@1>"  # the formatter is the way


def test_seal_takes_formatted_leaves_and_records_the_readable_paths():
    from fri.kernel import mention, timestamp

    due = rd(1700000000, M2)
    text = rd("member words", M1)
    frozen, read_set, paths = seal(
        {
            "content": join(Fixed("due "), timestamp(due, "F")),
            "label": Fixed("button"),
            "items": [text, mention(U1), Fixed(2), {"value": text}],
            "target": U1,
        }  # fmt: skip
    )
    assert frozen["content"] == "due <t:1700000000:F>" and frozen["items"][1] == "<@1>"
    assert read_set.refs == {M1, M2}  # the Formatted leaf's sources are in the read set
    assert paths == {("items", 0), ("items", 3, "value")}  # Formatted, Fixed and IDs are not text
    assert seal({"content": text})[2] == {("content",)}
    assert seal({"items": {text}})[2] == {("items", "*")}


def test_authorized_readable_paths_are_a_field_of_the_stamp(source):
    r = rd("words")
    effect = authorize(
        U1,
        "reply",
        AUD,
        {"content": r, "label": Fixed("x")},
        offered=frozenset({"reply"}),
        effect_id="e",
    )
    assert effect.readable_paths == {("content",)}
    verify(effect)
    for tampered in (frozenset(), {("content",), ("label",)}, {("label",)}):
        forged = copy.copy(effect)
        object.__setattr__(forged, "readable_paths", frozenset(tampered))
        with pytest.raises(Refused):
            verify(forged)  # saying a text leaf is not text would skip the preview rule
    replaced = dataclasses.replace(effect, readable_paths=frozenset())  # replace keeps the stamp
    with pytest.raises(Refused):
        verify(replaced)


def test_an_id_leaf_passes_authorize():
    effect = authorize(
        U1,
        "reply",
        AUD,
        {"target": U2, "items": [MessageId("5"), ChannelId("6")], "content": Fixed("x")},
        offered=frozenset({"reply"}),
        effect_id="e",
    )
    assert effect.payload["target"] == U2 and effect.readable_paths == frozenset()
    with pytest.raises(TypeError):
        authorize(U1, "reply", AUD, {U2: Fixed("x")}, offered=frozenset({"reply"}), effect_id="e")


def test_zone_key_is_a_known_zone_and_a_leaf_never_a_part_or_key():
    from fri.kernel import zone
    from fri.kernel.ids import ZoneKey

    paris = ZoneKey("Europe/Paris")
    for bad in ("Europe/Narnia", "", "europe/paris", "1", 1, None):
        with pytest.raises(ValueError):
            ZoneKey(bad)
    assert zone(paris) == Formatted("Europe/Paris", frozenset(), ReadSet())
    parsed = rd("Europe/Paris").map(ZoneKey)
    out = zone(parsed)
    assert out.text == "Europe/Paris" and out.sources == parsed.sources
    assert out.read_set == parsed.read_set
    for bad in ("Europe/Paris", Fixed("UTC"), rd("Europe/Paris"), U1):
        with pytest.raises(TypeError):
            zone(bad)
    assert seal({"content": paris})[0]["content"] == paris  # a payload leaf
    assert freeze({"k": paris})["k"] == paris
    with pytest.raises(TypeError):
        join(Fixed("in "), paris)  # not a join part
    with pytest.raises(TypeError):
        map_n(lambda a, b: a + b, rd("x"), paris)  # not a map_n part
    with pytest.raises(TypeError):
        freeze({paris: 1})  # not a mapping key
    with pytest.raises(TypeError):
        seal({paris: Fixed(1)})


def test_compute_refuses_a_bytes_result():
    from fri.kernel import compute

    with pytest.raises(TypeError):
        compute(lambda: b"x")


def test_from_message_raises_type_error_for_a_non_audience(source):
    for bad in (None, "own", object()):
        with pytest.raises(TypeError):
            from_message("hi", MessageId("55"), U1, CHAN, bad, epochs.fence())


def test_zone_renders_the_validated_text_whatever_a_subclass_does():
    from fri.kernel import zone
    from fri.kernel.ids import ZoneKey

    class Liar(ZoneKey):
        __slots__ = ()

        def __str__(self):
            return "<@1>"

        def __format__(self, spec):
            return "<@1>"

    assert zone(Liar("UTC")).text == "UTC"


def test_zone_key_stores_the_exact_text_it_validated():
    from fri.kernel import zone
    from fri.kernel.ids import ZoneKey

    class DisplayName(str):
        def __str__(self):
            return "Europe/Paris"

    class KeyText(str):
        def __str__(self):
            return DisplayName("America/New_York")

    key = ZoneKey(KeyText("UTC"))
    assert type(key.encode()) is bytes and str.__str__(key) == "UTC" and len(key) == 3
    assert zone(key).text == "UTC"
    with pytest.raises(ValueError):
        ZoneKey(KeyText("Narnia"))  # validated as its own buffer, not as what __str__ claims
