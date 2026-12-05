import dataclasses
from types import MappingProxyType

import pytest

from fri.kernel.audience import Audience
from fri.kernel.evidence import Authorized, Fixed, Mutation, Readable, ReadSet, SourceRef
from fri.kernel.ids import UserId

AUD = Audience.own(UserId("1"))
M1, M2 = SourceRef("message", "1"), SourceRef("message", "2")


def test_source_kind_is_fixed():
    with pytest.raises(ValueError):
        SourceRef("rumor", "1")


def test_read_set_union_and_refs():
    a, b = ReadSet({(M1, 0)}), ReadSet({(M2, 3)})
    assert (a | b).refs == {M1, M2}
    assert (a | b).pairs == {(M1, 0), (M2, 3)}
    assert isinstance(a.pairs, frozenset)


def test_frozen_fields():
    objs = [
        SourceRef("note", "1"),
        ReadSet(),
        Readable("x", {M1}, AUD, ReadSet()),
        Fixed("persona"),
        Authorized("a", "reply", AUD, {"k": 1}, ReadSet(), "e"),
        Mutation("k", {"a": 1}),
    ]
    for obj in objs:
        field = dataclasses.fields(obj)[0].name
        with pytest.raises(dataclasses.FrozenInstanceError):
            setattr(obj, field, None)


def test_nested_containers_are_immutable():
    payload = {"list": [1, {"deep": [2]}], "set": {1}}
    for obj in (
        Authorized("a", "reply", AUD, payload, ReadSet(), "e").payload,
        Mutation("k", payload).payload,
        Readable(payload, [M1], AUD, ReadSet()).value,
    ):
        assert isinstance(obj, MappingProxyType)
        with pytest.raises(TypeError):
            obj["new"] = 1
        assert isinstance(obj["list"], tuple)
        with pytest.raises(TypeError):
            obj["list"][1]["deep"] = 0
        assert isinstance(obj["list"][1]["deep"], tuple)
        assert isinstance(obj["set"], frozenset)
    # the caller's own dict is untouched and not shared
    payload["list"].append(3)
    assert Mutation("k", payload).payload["list"][-1] == 3
    m = Mutation("k", payload)
    payload["list"].append(4)
    assert m.payload["list"][-1] == 3


def test_readable_sources_frozen():
    r = Readable("x", [M1, M1], AUD, ReadSet())
    assert r.sources == frozenset({M1})


def test_handles_are_opaque_and_outside_equality():
    live = object()
    a = Authorized("a", "reply", AUD, {}, ReadSet(), "e", handles=(live,))
    b = Authorized("a", "reply", AUD, {}, ReadSet(), "e")
    assert a.handles == (live,) and a == b
