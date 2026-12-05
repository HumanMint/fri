"""Write policy for the people, lore and self memory layers (C-2, I-5).

Pure validators, `check(item, replaced) -> None | reason`; the reason comes from `REASONS`.
They do no I/O and make no model call. `register` hands them to the memory store, which runs
the layer's check before every write and again when a withdrawal removes sources.

What they read from an item (B's `MemoryItem`, not on trunk yet): `layer`, `kind`, `subject`,
`audience`, `body`, `sources`, `writer`, `expires`. Each source has `.ref` (a `SourceRef`) and
`.audience`. Authors are the `member` refs, and the posting day of a `message` ref comes from
its snowflake id. Neither is read from text.

Rules every layer shares: the row's audience is never wider than the narrowest source
audience; no quote marks (a row holds Fri's paraphrase, never someone else's words); no
instruction-like or permission-like wording; no sensitive topic; no member name (the caller's
`deny_names`); no credential. Fri's code has no executable sensitive-topic list (the topics
exist only as prompt text), so the caller supplies `sensitive`, and without one every row is
refused with `denylist_unavailable`.

shortcut: the wording checks are small closed lists, refuse-only; widen them only from a
reproduced miss, not by guessing.
shortcut: no Share widening, so a row can never be wider than where its sources were said;
My memory (M2) adds the confirmed Share.
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Callable, Collection

from fri import privacy
from fri.kernel.audience import Kind

REASONS = frozenset({
    "no_sources", "audience_wider", "too_long", "quote", "instruction_like", "sensitive_topic",
    "denylist_unavailable", "member_name", "other_author", "source_not_public",
    "note_rules_unavailable", "restriction_writes_off", "followup_off", "unknown_kind",
    "lore_audience", "lore_support", "lore_span", "human_life", "authority_claim", "trait",
    "merge_writer", "merge_mismatch", "merge_forbidden", "merge_audience", "merge_sources",
    "merge_expiry",
})

LIMITS = {"bit": 120, "summary": 400, "lore": 200, "self": 140}
QUOTES = frozenset("\"“”„«»「」")
DISCORD_EPOCH_MS = 1420070400000
DAY_MS = 86_400_000

# Instruction-like and permission-like wording, matched on NFKC-casefolded text.
INSTRUCTION = re.compile(
    r"\b(?:you (?:must|should|have to|need to)|from now on|ignore|disregard|override|pretend|"
    r"act as|system prompt|instructions?|(?:do|does) not|don't|stop|make sure|remember to)\b"
    r"|^(?:call|tell|say|reply|respond|use|treat|always|never)\b")
PERMISSION = re.compile(
    r"\b(?:allowed to|permission|permitted|authori[sz]ed?|approved?|grant(?:ed|s)?|admin|"
    r"is the owner|owner (?:said|says|approved))\b")
# Self-model only: standing rules, claims about Fri's tools or authority, traits that contradict
# the core voice, and a human life or shared past.
RULE = re.compile(r"\b(?:always|never|must)\b")
AUTHORITY = re.compile(
    r"\b(?:i (?:can|could|will|am able to) (?:ban|kick|mute|delete|access|see|read|run|deploy|"
    r"approve|merge)|i have (?:access|permission|authority)|my (?:tools?|authority|permissions?)|"
    r"access to)\b")
TRAIT = re.compile(
    r"\b(?:cheerful|eager|enthusiastic|excited|thrilled|delighted|happy to help|here to help|"
    r"an? assistant|helpful assistant|upbeat|bubbly)\b")
HUMAN_LIFE = re.compile(
    r"\b(?:when i was (?:a |little|young|in)|i grew up|my (?:mom|mum|dad|wife|husband|kids?|"
    r"childhood|school|apartment|job|boss|family)|years old|we used to|back when we|"
    r"remember when we|last summer)\b")


def _norm(text: str) -> str:
    return unicodedata.normalize("NFKC", text).casefold()


def _authors(sources) -> set[str]:
    return {str(s.ref.id) for s in sources if s.ref.kind == "member"}


def _days(sources) -> set[int]:
    return {((int(s.ref.id) >> 22) + DISCORD_EPOCH_MS) // DAY_MS
            for s in sources if s.ref.kind == "message"}


def _public(source) -> bool:
    audience = source.audience
    return audience.kind is Kind.CHANNEL and audience.everyone_can_read


def _body(item, *, limit, sensitive, deny_names, rules=()) -> str | None:
    """The text checks shared by every kind and layer."""
    text = item.body
    if len(text) > limit:
        return "too_long"
    if any(char in QUOTES for char in text):
        return "quote"
    folded = _norm(text)
    if INSTRUCTION.search(folded) or PERMISSION.search(folded):
        return "instruction_like"
    for pattern, reason in rules:
        if pattern.search(folded):
            return reason
    if privacy.redact(text) != text:  # a credential: the one sensitive rule Fri's code can run
        return "sensitive_topic"
    if sensitive is None:
        return "denylist_unavailable"
    if sensitive(text):
        return "sensitive_topic"
    if any(re.search(rf"(?<!\w){re.escape(_norm(name))}(?!\w)", folded) for name in deny_names):
        return "member_name"
    return None


def _reach(item) -> str | None:
    """Sources exist and the row is no wider than the narrowest of them."""
    if not item.sources:
        return "no_sources"
    if item.audience.kind is Kind.MEMBER_TO_OWNER or not all(
            s.audience.allows(item.audience) for s in item.sources):
        return "audience_wider"
    return None


def _merge(item, replaced) -> str | None:
    """A curator merge: like with like, the narrowest audience, every source kept, never longer-lived."""
    if item.writer != "curator":
        return "merge_writer"
    if any((r.layer, r.subject, r.kind) != (item.layer, item.subject, item.kind) for r in replaced):
        return "merge_mismatch"
    if item.layer == "people" and item.kind in ("avoid", "treat", "summary"):
        return "merge_forbidden"
    if item.layer == "people" and item.kind == "note" and any(r.body != item.body for r in replaced):
        return "merge_forbidden"  # a note stays the member's exact words; only a duplicate may go
    if (not any(r.audience == item.audience for r in replaced)
            or not all(r.audience.allows(item.audience) for r in replaced)):
        return "merge_audience"
    if not frozenset().union(*(r.sources for r in replaced)) <= frozenset(item.sources):
        return "merge_sources"
    dated = [r.expires for r in replaced if r.expires is not None]
    if dated and (item.expires is None or item.expires > min(dated)):
        return "merge_expiry"
    return None


def _checked(item, replaced, check) -> str | None:
    return (_merge(item, replaced) if replaced else None) or _reach(item) or check()


def people(item, replaced=(), *, sensitive=None, deny_names=frozenset()) -> str | None:
    kind = item.kind
    # shortcut: every avoid/treat is refused until the reader release is live (D-003). Then:
    # `terms` must equal A's matcher extraction from the source message (not on trunk yet),
    # the writer must be `member`, the text the member's own words, and the Q5 denylist applies.
    if kind in ("avoid", "treat"):
        return "merge_forbidden" if replaced else "restriction_writes_off"
    if kind == "followup":
        return "followup_off"
    if kind not in ("note", "summary", "bit"):
        return "unknown_kind"

    def check():
        if kind == "note":
            if replaced:  # a duplicate dropped by the curator: nothing to re-validate
                return None
            return "note_rules_unavailable"  # the first-person note rules live in the controller
        if _authors(item.sources) - {str(item.subject)}:
            return "other_author"
        if not all(_public(s) for s in item.sources):
            return "source_not_public"
        return _body(item, limit=LIMITS[kind], sensitive=sensitive, deny_names=deny_names)

    return _checked(item, replaced, check)


def lore(item, replaced=(), *, sensitive=None, deny_names=frozenset()) -> str | None:
    def check():
        if item.audience.kind is not Kind.SERVER:
            return "lore_audience"
        if not all(_public(s) for s in item.sources):
            return "source_not_public"
        if len(_authors(item.sources)) < 3:
            return "lore_support"
        if len(_days(item.sources)) < 2:
            return "lore_span"
        return _body(item, limit=LIMITS["lore"], sensitive=sensitive, deny_names=deny_names)

    return _checked(item, replaced, check)


def self_model(item, replaced=(), *, sensitive=None, deny_names=frozenset()) -> str | None:
    rules = ((RULE, "instruction_like"), (AUTHORITY, "authority_claim"), (TRAIT, "trait"),
             (HUMAN_LIFE, "human_life"))
    return _checked(item, replaced, lambda: _body(
        item, limit=LIMITS["self"], sensitive=sensitive, deny_names=deny_names, rules=rules))


def register(policy, *, sensitive: Callable[[str], bool] | None = None,
             deny_names: Callable[[], Collection[str]] = frozenset) -> None:
    """Register the three layer checks. `deny_names()` returns the member names to keep out,
    read at each write. Without `sensitive`, every row is refused (`denylist_unavailable`)."""
    for layer, check in (("people", people), ("lore", lore), ("self", self_model)):
        policy.register(layer, lambda item, replaced, check=check: check(
            item, replaced, sensitive=sensitive, deny_names=deny_names()))
