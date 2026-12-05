import copy
import dataclasses
import enum
import os
import subprocess
import sys
from pathlib import Path

import pytest

from fri.kernel import budget, derive, policy
from fri.kernel.audience import Audience
from fri.kernel.evidence import (
    Authorized,
    Fixed,
    Readable,
    ReadSet,
    SourceRef,
    seal,
)
from fri.kernel.ids import ConversationId, UserId
from fri.kernel.requests import assemble

SRC = Path(__file__).resolve().parents[2] / "src"
ME, OTHER = UserId("1"), UserId("2")
AUD = Audience.own(ME)
DM = Audience.dm(ME, ConversationId("private:1"))
CHAN = Audience.channel(ConversationId("public:7"), everyone_can_read=True)
CLOSED = Audience.channel(ConversationId("public:7"), everyone_can_read=False)
OTHER_CHAN = Audience.channel(ConversationId("public:8"), everyone_can_read=True)
REF = SourceRef("turn", "1")


class Color(enum.Enum):
    RED = "red"


def rd(value, audience, ref=REF):
    return Readable(value, {ref}, audience, ReadSet({(ref, 0)}))


def call(action="reply", offered=frozenset({"reply"}), audience=AUD, payload=None, **kw):
    kw.setdefault("effect_id", "e1")
    payload = {"content": Fixed("hi"), "count": Fixed(1)} if payload is None else payload
    return policy.authorize(ME, action, audience, payload, offered=offered, **kw)


def test_authorize_returns_the_sealed_effect():
    r = rd("what they said", AUD)
    a = call(payload={"content": r, "label": Fixed("x")})
    assert isinstance(a, Authorized) and a.action == "reply" and a.effect_id == "e1"
    assert a.payload["content"] == "what they said" and a.payload["label"] == "x"
    assert a.read_set == r.read_set and a.handles == ()
    assert call(payload={"count": Fixed(1)}).read_set == ReadSet()


def test_bytes_need_provenance_too():
    assert call(payload={"file": rd(b"\x89PNG", AUD)}).payload["file"] == b"\x89PNG"
    assert call(payload={"file": Fixed(b"\x00")}).payload["file"] == b"\x00"
    with pytest.raises(TypeError):
        call(payload={"file": b"raw bytes"})


def test_payload_without_provenance_is_refused():
    with pytest.raises(TypeError):
        call(payload={"content": "plain member text"})


def test_a_reply_built_from_a_dm_cannot_be_authorized_for_a_channel():
    evidence = rd("what they said", DM)
    request = assemble(DM, [Fixed("persona"), evidence])  # a DM request is fine
    assert request.read_set.audiences == {DM}
    # the caller supplies no read set and no basis: the evidence carries its own audience
    assert call(audience=DM, payload={"content": evidence}).audience == DM
    with pytest.raises(policy.Refused, match="evidence"):
        call(audience=CHAN, payload={"content": evidence})
    with pytest.raises(policy.Refused):
        call(audience=CHAN, payload={"items": [{"nested": evidence}]})  # however deep


def test_reach_rules():
    assert call(audience=CHAN).audience == CHAN  # a fixed notice carries no audience
    closed = rd("c", CLOSED)
    assert call(audience=CLOSED, payload={"content": closed}).audience == CLOSED
    with pytest.raises(policy.Refused):
        call(audience=OTHER_CHAN, payload={"content": closed})
    with pytest.raises(policy.Refused):
        call(audience=CHAN, payload={"content": closed})  # the same channel, opened to everyone
    note = rd("note", Audience.shared(ME))  # a SHARED note keeps SHARED, wherever it was learned
    assert call(audience=CHAN, payload={"content": note}).audience == CHAN


def test_derive():
    a, b = (
        rd("a", AUD, SourceRef("turn", "1")),
        rd("b", Audience.shared(ME), SourceRef("note", "2")),
    )
    out = derive("summary", [a, b], DM)
    assert isinstance(out, Readable) and out.value == "summary" and out.audience == DM
    assert out.sources == a.sources | b.sources
    assert out.read_set.pairs == a.read_set.pairs | b.read_set.pairs
    assert {AUD, Audience.shared(ME)} <= out.read_set.audiences
    with pytest.raises(ValueError):
        derive("x", [], DM)
    with pytest.raises(policy.Refused):
        derive("x", [rd("d", DM)], CHAN)


def test_actor_is_a_user_id():
    with pytest.raises(TypeError):
        policy.authorize("1", "reply", AUD, {}, offered=frozenset({"reply"}), effect_id="e")


def test_the_stamp_verifies_and_covers_every_field():
    effect = call(payload={"content": rd("hi", AUD)})
    policy.verify(effect)  # does not raise
    assert effect.stamp and "stamp" not in repr(effect)
    for field, other in (
        ("payload", {"content": "other"}),
        ("audience", DM),
        ("action", "pin"),
        ("effect_id", "e2"),
        ("actor", OTHER),
        ("read_set", ReadSet()),
    ):
        changed = copy.copy(effect)
        object.__setattr__(changed, field, other)
        with pytest.raises(policy.Refused):
            policy.verify(changed)
    unstamped = Authorized(ME, "reply", AUD, {}, ReadSet(), "e")
    with pytest.raises(policy.Refused):
        policy.verify(unstamped)
    other_process_stamp = dataclasses.replace(effect, stamp=b"x" * 32)
    with pytest.raises(policy.Refused):
        policy.verify(other_process_stamp)


def test_handles_pass_through():
    live = object()
    assert call(handles=(live,)).handles == (live,)


def test_effect_id_is_derived():
    args = {"count": 1, "items": [1, 2], "label": "é"}
    one = policy.effect_id("t1", "send", args)
    assert one == policy.effect_id("t1", "send", {"label": "é", "items": [1, 2], "count": 1})
    assert len(one) == 16 and int(one, 16) >= 0
    assert one != policy.effect_id("t2", "send", args)
    assert one != policy.effect_id("t1", "react", args)
    assert one != policy.effect_id("t1", "send", {**args, "count": 2})
    frozen = seal({"count": Fixed(1), "items": [Fixed(1), Fixed(2)], "label": Fixed("é")})[0]
    assert one == policy.effect_id("t1", "send", frozen)
    assert policy.effect_id("t\0", "x", {}) != policy.effect_id(
        "t", "\0x", {}
    )  # no separator trick
    policy.effect_id("t", "send", {"a": "\ud800"})  # a lone surrogate can't raise


def test_digest_tags_bytes_and_orders_sets_without_the_hash_seed():
    assert policy.payload_digest("x", AUD, {"a": b"AB"}) != policy.payload_digest(
        "x", AUD, {"a": "4142"}
    )
    assert policy.effect_id("t", "x", {"a": b"AB"}) != policy.effect_id("t", "x", {"a": "4142"})
    script = (
        "from fri.kernel import policy\n"
        "print(policy.effect_id('t', 'x', {'s': frozenset({'b', 'a', 'zz', 'm', 'q', 'k', 'é'}),"
        " 'n': frozenset({3, 1, 2, 10, 7})}))"
    )
    ids = set()
    for seed in ("1", "2", "3"):
        env = {**os.environ, "PYTHONHASHSEED": seed, "PYTHONPATH": str(SRC)}
        out = subprocess.run(
            [sys.executable, "-c", script], env=env, capture_output=True, text=True, timeout=60
        )
        assert out.returncode == 0, out.stderr
        ids.add(out.stdout.strip())
    assert len(ids) == 1


def test_the_encoding_cannot_be_forged_by_application_data():
    d = lambda v: policy.payload_digest("reply", AUD, {"data": v})  # noqa: E731
    pairs = [
        (b"AB", {"$bytes": "4142"}),
        (b"AB", "4142"),
        ((1, 2), frozenset({1, 2})),
        ((1, 2), [1, 2, None]),
        (1, True),
        (1, 1.0),
        (1, "1"),
        (None, "None"),
        (None, ""),
        ("a", ("a",)),
        ({"a": 1}, (("a", 1),)),
        ({"s": "x"}, ["s", "x"]),
        (UserId("1"), "1"),
        (UserId("1"), ConversationId("private:1")),
        (UserId("1"), 1),
        ("x", Color.RED),
        ({1: 1}, {"1": 1}),
    ]
    for a, b in pairs:
        assert d(a) != d(b), (a, b)
    assert d({"a": 1, "b": 2}) == d({"b": 2, "a": 1})
    assert d(frozenset({3, 1, 2})) == d(frozenset({1, 2, 3}))
    assert d((1, 2)) == d([1, 2])  # a list and a tuple are the same sealed value
    with pytest.raises(TypeError):
        d(object())


def test_payload_digest_covers_action_audience_and_payload():
    p = {"a": 1, "b": 2}
    d = policy.payload_digest("pin", AUD, p)
    assert d == policy.payload_digest("pin", AUD, {"b": 2, "a": 1}) and len(d) == 64
    assert d != policy.payload_digest("unpin", AUD, p)
    assert d != policy.payload_digest("pin", DM, p)
    assert d != policy.payload_digest("pin", AUD, {"a": 1, "b": 3})


def test_not_offered_is_refused():
    with pytest.raises(policy.Refused, match="not offered"):
        call(action="delete_channel")


def test_required_permissions():
    need = frozenset({"manage"})
    both = policy.Permissions(fri=need, asker=need)
    assert call(required=need, permissions=both).action == "reply"
    for perms in (
        None,
        policy.Permissions(fri=frozenset(), asker=need),
        policy.Permissions(fri=need, asker=frozenset()),
    ):
        with pytest.raises(policy.Refused):
            call(required=need, permissions=perms)
    assert call(permissions=None).action == "reply"  # nothing required


def test_confirmation(monkeypatch):
    monkeypatch.setattr(policy, "NEEDS_CONFIRMATION", frozenset({"pin"}))
    offered = frozenset({"pin", "reply"})
    payload = {"content": Fixed("hi")}
    digest = policy.payload_digest("pin", AUD, seal(payload)[0])
    good = policy.Confirmation(ME, digest)
    assert call("pin", offered, payload=payload, confirmation=good).action == "pin"
    assert call("reply", offered, payload=payload).action == "reply"
    for bad in (
        None,
        policy.Confirmation(OTHER, digest),  # someone else's yes
        policy.Confirmation(ME, policy.payload_digest("pin", AUD, {"content": "other"})),
        policy.Confirmation(ME, policy.payload_digest("unpin", AUD, seal(payload)[0])),
        policy.Confirmation(ME, policy.payload_digest("pin", DM, seal(payload)[0])),
    ):
        with pytest.raises(policy.Refused):
            call("pin", offered, payload=payload, confirmation=bad)


def test_budget_is_declared_for_m2():
    with pytest.raises(NotImplementedError):
        budget.reserve(1, "reply")
    with pytest.raises(NotImplementedError):
        budget.Reservation().settle(1)
    with pytest.raises(NotImplementedError):
        budget.Reservation().release()
    assert issubclass(budget.OverBudget, Exception)


def test_kernel_paths_manifest():
    lines = (Path(budget.__file__).parent / "KERNEL_PATHS").read_text().splitlines()
    assert "src/fri/kernel/**" in lines and "tests/kernel/**" in lines


class Other(enum.Enum):
    RED = "red"  # same value, other class


def test_distinct_values_never_share_an_encoding():
    emoji, pair = "\U0001f642", chr(0xD83D) + chr(0xDE42)  # a character and its surrogate pair
    assert emoji != pair
    d = lambda v: policy.payload_digest("reply", AUD, {"data": v})  # noqa: E731
    assert d(Fixed(emoji).text) != d(Fixed(pair).text)
    assert d(Color.RED) != d(Other.RED)
    assert d(Color.RED) == d(Color.RED)
    assert d(chr(0xD800)) != d(chr(0xD801))  # a lone surrogate still encodes

    def effect(text, enum_member=Color.RED):
        return policy.authorize(
            ME, "reply", AUD, {"content": Fixed(text), "flag": enum_member},
            offered=frozenset({"reply"}), effect_id="e",
        )  # fmt: skip

    assert policy._mac(effect(emoji)) != policy._mac(effect(pair))
    assert policy._mac(effect(emoji)) != policy._mac(effect(emoji, Other.RED))
    policy.verify(effect(pair))  # a lone-surrogate-bearing effect still stamps and verifies
    ids = lambda t: policy.effect_id("t", "reply", {"text": t})  # noqa: E731
    assert ids(emoji) != ids(pair)


def test_floats_encode_by_their_bits():
    import struct

    nan_a = struct.unpack(">d", bytes.fromhex("7ff8000000000001"))[0]
    nan_b = struct.unpack(">d", bytes.fromhex("7ff8000000000002"))[0]
    d = lambda v: policy.payload_digest("reply", AUD, {"data": v})  # noqa: E731
    assert d(nan_a) != d(nan_b) and d(nan_a) == d(nan_a)
    assert d(0.0) != d(-0.0) and d(1.5) == d(1.5) and d(1.5) != d(2.5)
