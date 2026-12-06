import copy
import dataclasses
from pathlib import Path

import pytest

from fri.kernel import budget, policy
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

ME, OTHER = UserId("1"), UserId("2")
AUD = Audience.own(ME)
DM = Audience.dm(ME, ConversationId("private:1"))
CHAN = Audience.channel(ConversationId("public:7"), everyone_can_read=True)
REF = SourceRef("turn", "1")


def rd(value, audience, ref=REF):
    return Readable(value, {ref}, audience, ReadSet({(ref, 0)}))


def call(action="reply", offered=frozenset({"reply"}), audience=AUD, payload=None, **kw):
    kw.setdefault("effect_id", "e1")
    payload = {"content": Fixed("hi"), "count": Fixed(1)} if payload is None else payload
    return policy.authorize(ME, action, audience, payload, offered=offered, **kw)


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


def test_kernel_paths_manifest():
    lines = (Path(budget.__file__).parent / "KERNEL_PATHS").read_text().splitlines()
    assert "src/fri/kernel/**" in lines and "tests/kernel/**" in lines
