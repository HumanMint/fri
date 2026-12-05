from pathlib import Path

import pytest

from fri.kernel import budget, policy
from fri.kernel.audience import Audience
from fri.kernel.evidence import Authorized, ReadSet
from fri.kernel.ids import UserId

AUD = Audience.own(UserId("1"))


def call(action="reply", offered=frozenset({"reply"}), confirmed=False):
    return policy.authorize(
        "fri", action, AUD, {"text": "hi"}, ReadSet(), offered=offered, confirmed=confirmed
    )


def test_authorize_returns_frozen_effect_with_fresh_id():
    a, b = call(), call()
    assert isinstance(a, Authorized) and a.action == "reply" and a.actor == "fri"
    assert a.effect_id != b.effect_id


def test_not_offered_is_refused():
    with pytest.raises(policy.NotAuthorized):
        call(action="delete_channel")


def test_unconfirmed_action_that_needs_confirmation(monkeypatch):
    monkeypatch.setattr(policy, "NEEDS_CONFIRMATION", frozenset({"pin"}))
    offered = frozenset({"pin", "reply"})
    with pytest.raises(policy.NotAuthorized):
        call("pin", offered)
    assert call("pin", offered, confirmed=True).action == "pin"
    assert call("reply", offered).action == "reply"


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
