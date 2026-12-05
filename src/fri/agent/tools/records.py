"""I-4's call and result records, and the turn's transcript of them (the loop's one history)."""

from __future__ import annotations

from dataclasses import dataclass
from types import MappingProxyType
from typing import Any, Mapping

from fri.fri_outcomes import Outcome
from fri.kernel.evidence import Fixed, Readable


def _args(value: Mapping[str, Any]) -> Mapping[str, Any]:
    return MappingProxyType(dict(value))


@dataclass(frozen=True)
class ToolCall:
    """What one step's response asked for. `args` maps each argument name to its value: a `Readable`
    mapped from the step's response (strings, and numbers and IDs too, per C-2), through `wrap_step`."""

    call_id: str
    turn_id: str
    step: Fixed  # Fri's own number.
    name: str
    args: Mapping[str, Any]
    proposed_by: tuple[str, str]  # (provider, model) that answered the step proposing it.

    def __post_init__(self) -> None:
        object.__setattr__(self, 'args', _args(self.args))


@dataclass(frozen=True)
class ToolResult:
    """`evidence` is today's receipt dict until dispatch returns a `Readable`; `notice` is fixed text a member
    may be shown; `receipt` is the sink's receipt: a `policy.Confirmation` for a prepared payload."""

    call_id: str
    outcome: Outcome
    evidence: Any
    notice: Fixed | None
    effect_id: str | None
    receipt: Any
    offer_after: Mapping[str, Any] | None


def wrap_step(values: Mapping[str, Any]) -> Mapping[str, Any]:
    """The one place a step's parsed argument values become `Readable`s, generic for every tool."""
    # shortcut: dispatch does not return a Readable yet, wire when it does
    return values


def unwrapped(value: Any) -> Any:
    """A value without its provenance wrapper, for validation and for the effect ID's hash only."""
    return value.value if isinstance(value, Readable) else value


@dataclass(frozen=True)
class Transcript:
    """The turn's `(ToolCall, ToolResult)` pairs, plus the turn's one read set. `read_ids` is an interim
    `frozenset` of message IDs (as text), not the kernel's `ReadSet`: B-6 replaces it."""

    steps: tuple[tuple[ToolCall, ToolResult], ...] = ()
    read_ids: frozenset[str] = frozenset()

    def receipts(self) -> list[dict]:
        """Today's `action_results`, byte for byte: the receipt dicts the tools returned."""
        return [result.evidence for _, result in self.steps]


def rendered(context: dict) -> dict:
    """Replace the loop's transcript in a request's context with the `action_result` and `action_results`
    the prompt has always read, so its bytes don't change."""
    transcript = context.pop('transcript', None)
    if transcript is not None:
        receipts = transcript.receipts()
        context['action_result'], context['action_results'] = (receipts[-1] if receipts else None), receipts
    return context
