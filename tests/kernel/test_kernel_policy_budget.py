from pathlib import Path

import pytest

from fri.kernel import budget, policy
from fri.kernel.audience import Audience
from fri.kernel.evidence import Authorized, Fixed, Readable, ReadSet, SourceRef
from fri.kernel.ids import ConversationId, UserId
from fri.kernel.requests import assemble

ME, OTHER = UserId("1"), UserId("2")
AUD = Audience.own(ME)
PAYLOAD = {"text": "hi", "tags": ["a", "b"]}


def call(action="reply", offered=frozenset({"reply"}), **kw):
    kw.setdefault("effect_id", "e1")
    return policy.authorize("1", action, AUD, PAYLOAD, ReadSet(), offered=offered, **kw)


def test_authorize_returns_the_effect():
    a = call()
    assert isinstance(a, Authorized) and a.action == "reply" and a.effect_id == "e1"
    assert a.handles == ()


def authorize_to(audience, read_set):
    return policy.authorize(
        "1", "reply", audience, {}, read_set, offered=frozenset({"reply"}), effect_id="e"
    )


def test_reply_built_from_a_dm_cannot_be_authorized_for_a_channel():
    dm = Audience.dm(ME, ConversationId("private:1"))
    chan = Audience.channel(ConversationId("public:7"), everyone_can_read=True)
    evidence = Readable("what they said", {SourceRef("turn", "1")}, dm, ReadSet())
    request = assemble(dm, [Fixed("persona"), evidence])  # a DM request is fine
    assert authorize_to(dm, request.read_set).audience == dm
    with pytest.raises(policy.Refused, match="evidence"):
        authorize_to(chan, request.read_set)  # nothing the caller sets decides this


def test_reach_rules():
    chan = Audience.channel(ConversationId("public:7"), everyone_can_read=True)
    closed = Audience.channel(ConversationId("public:7"), everyone_can_read=False)
    other = Audience.channel(ConversationId("public:8"), everyone_can_read=True)
    assert authorize_to(chan, ReadSet()).audience == chan  # a fixed notice carries no audience
    assert authorize_to(closed, ReadSet(audiences={closed})).audience == closed
    with pytest.raises(policy.Refused):
        authorize_to(other, ReadSet(audiences={closed}))
    with pytest.raises(policy.Refused):  # one bad audience among good ones
        authorize_to(
            chan, ReadSet(audiences={chan, Audience.own(ME)}) | ReadSet(audiences={closed})
        )
    # a SHARED note keeps SHARED, wherever it was learned
    note = Readable("note", {SourceRef("note", "1")}, Audience.shared(ME), ReadSet())
    assert authorize_to(chan, ReadSet.of([note])).audience == chan


def test_handles_pass_through():
    live = object()
    assert call(handles=(live,)).handles == (live,)


def test_effect_id_is_derived():
    one = policy.effect_id("t1", "send", {"a": 1, "b": [1, 2], "c": "é"})
    assert one == policy.effect_id("t1", "send", {"c": "é", "b": [1, 2], "a": 1})
    assert len(one) == 16 and int(one, 16) >= 0
    assert one != policy.effect_id("t2", "send", {"a": 1, "b": [1, 2], "c": "é"})
    assert one != policy.effect_id("t1", "react", {"a": 1, "b": [1, 2], "c": "é"})
    assert one != policy.effect_id("t1", "send", {"a": 2, "b": [1, 2], "c": "é"})
    frozen = Authorized("1", "x", AUD, {"a": 1, "b": [1, 2], "c": "é"}, ReadSet(), "e").payload
    assert one == policy.effect_id("t1", "send", frozen)


def test_payload_digest_is_canonical():
    assert policy.payload_digest({"a": 1, "b": 2}) == policy.payload_digest({"b": 2, "a": 1})
    assert len(policy.payload_digest({})) == 64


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
    good = policy.Confirmation(ME, policy.payload_digest(PAYLOAD))
    assert call("pin", offered, confirmation=good).action == "pin"
    assert call("reply", offered).action == "reply"
    for bad in (
        None,
        policy.Confirmation(OTHER, good.payload_digest),  # someone else's yes
        policy.Confirmation(ME, policy.payload_digest({"text": "other"})),  # another payload
    ):
        with pytest.raises(policy.Refused):
            call("pin", offered, confirmation=bad)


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
