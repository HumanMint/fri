"""Spend control (I-1, D-003): reserve before dispatch, settle or release after. Bodies land in M2."""

from __future__ import annotations


class OverBudget(Exception):
    """The reservation would pass the month's limit."""


class Reservation:
    def settle(self, actual: int) -> None:
        """Replace the reserved amount with what was actually spent (micros)."""
        raise NotImplementedError("M2")

    def release(self) -> None:
        """Give the reservation back unspent."""
        raise NotImplementedError("M2")


def reserve(micros: int, purpose: str) -> Reservation:
    """Reserve `micros` for `purpose` before a dispatch. Raises `OverBudget`."""
    raise NotImplementedError("M2")
