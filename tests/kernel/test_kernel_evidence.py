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
    seal,
)
from fri.kernel.ids import ChannelId, ConversationId, UserId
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
