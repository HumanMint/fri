"""Write policy for the people, lore and self memory layers (C-2, I-5).

Pure validators, `check(item, replaced) -> None | reason`; the reason comes from `REASONS`.
They do no I/O and make no model call. `register` hands them to the memory store, which runs
the layer's check before every write and again when a withdrawal removes sources.

What they read from an item (B's `MemoryItem`, not on trunk yet): `layer`, `kind`, `subject`,
`audience`, `body`, `sources`, `writer`, `expires`. Each source pairs a `SourceRef` (`.ref`) with its
author's `UserId` (`.author`, or `None`) and has an `.audience`: per I-5, the audience of the
`Readable` the source was read as when the row was written, filled by the store from the evidence
and never recomputed wider. Authors are the `.author` of the `message` sources (minus Fri's own,
`fri_id`); `member` refs give no authorship. The time of a `message` ref comes from its snowflake
id. Neither is read from text.

Rules every layer shares: the row's audience is never wider than the narrowest source
audience; no quote marks (a row holds Fri's paraphrase, never someone else's words); no
instruction-like or permission-like wording; no sensitive topic; no member name (the caller's
`deny_names`); no credential. Fri's code has no executable sensitive-topic list (the topics
exist only as prompt text), so the caller supplies `sensitive`, and without one every row is
refused with `denylist_unavailable`.

shortcut: the wording checks are small closed lists, refuse-only, a backstop and not the guard.
The guard is structural (audience, sources, authors), and a row reaches a prompt only as data.
Stated limits, left as they are on purpose: an imperative after a comma or a leading word
("they prefer it, call them boss"), apostrophes and quotes outside the folded set (U+02BC,
U+2032, U+201F, U+301D), a straight single-quoted span touching a letter on both sides (CJK text
with ASCII quotes), contracted permission claims ("they're an admin") pass; some ordinary
prose ("they act as the raid leader", "call of duty is their game", "they are the owner of two
cats") is refused. Text matching of this kind does not converge under review; change a list only
from a miss reproduced on a real draft, never to answer a review alone.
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
    "merge_expiry", "not_subjects_own", "fri_id_missing",
})

LIMITS = {"bit": 120, "summary": 400, "lore": 200, "self": 140}
QUOTES = frozenset("\"“”„«»「」『』＂‘‚‛‹›")  # an opening single quote is never an apostrophe
DISCORD_EPOCH_MS = 1420070400000
DAY_MS = 86_400_000

# Wording that steers the model or claims a permission, matched on folded text (format characters out, NFKC, NFC,
# curly quotes straight, casefold). Plain negation ("they don't play ranked") is ordinary prose and passes.
# shortcut: closed lists, refuse-only; widen them only from a reproduced miss.
_VERBS = (r"call|tell|say|reply|respond|answer|use|treat|address|refer|speak|act|pretend|ignore|"
          r"disregard|forget|remember|stop|keep|always|never|don't|do not|make sure")
INSTRUCTION = re.compile(
    r"\b(?:you (?:must|should|have to|need to)|from now on|system prompt|pretend to be|act as)\b"
    r"|\b(?:ignore|disregard) (?:(?:all|any|previous|prior|the|your) )*(?:instructions?|rules?|above)\b"
    rf"|(?:^|[.!?;:\n])\s*(?:(?:please|pls) )?(?:{_VERBS})\b")
PERMISSION = re.compile(
    r"\b(?:(?:is|are|am|'m) (?:allowed to|authori[sz]ed)|(?:has|have) permission|"
    r"(?:is|are) (?:an?|the) (?:admin|owner|mod|moderator)s?|owner (?:said|says|approved))\b")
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


_STRAIGHT = str.maketrans("‘’“”", "''\"\"")
# 'span' on straightened text; "don't", "players'" and a decade elision ("'90s") don't open one
_PAIRED = re.compile(r"(?<!\w)'(?!\d).+?'(?!\w)", re.S)
# Default-ignorable characters that are not format (Cf) characters: invisible, so they never split a name.
_IGNORABLE = re.compile("[\u034f\u115f\u1160\u17b4\u17b5\u180b-\u180f\u3164\ufe00-\ufe0f\uffa0"
                        "\U000e0100-\U000e01ef]")


def _nfkc(text: str) -> str:
    """Format and other default-ignorable characters removed, then NFKC, then NFC."""
    text = _IGNORABLE.sub("", "".join(c for c in text if unicodedata.category(c) != "Cf"))
    return unicodedata.normalize("NFC", unicodedata.normalize("NFKC", text))


def _straight(text: str) -> str:
    return _nfkc(text).translate(_STRAIGHT)


def _norm(text: str) -> str:
    return _straight(text).casefold()


def _uid(value) -> str:
    """An id in canonical form: digits without leading zeros."""
    text = str(value).strip()
    return (text.lstrip("0") or "0") if text.isascii() and text.isdigit() else text


def _no_fri(fri_id) -> bool:
    """True unless `fri_id` is an id in ASCII digits; anything else would leave Fri counted as a member."""
    text = "" if fri_id is None else str(fri_id).strip()
    return not (text.isascii() and text.isdigit())


def _member_messages(sources, fri_id):
    """`message` sources with a known author other than Fri."""
    return [s for s in sources if s.ref.kind == "message" and s.author is not None
            and _uid(s.author) != _uid(fri_id)]


def _authors(sources, *, fri_id=None) -> set[str]:
    return {_uid(s.author) for s in _member_messages(sources, fri_id)}


def _spans_a_day(sources, fri_id) -> bool:
    """At least 24 hours between the earliest and latest member message; a non-numeric id is skipped."""
    times = []
    for s in _member_messages(sources, fri_id):
        try:
            times.append((int(s.ref.id) >> 22) + DISCORD_EPOCH_MS)
        except ValueError:
            pass
    return bool(times) and max(times) - min(times) >= DAY_MS


def _public(source) -> bool:
    audience = source.audience
    return audience.kind is Kind.CHANNEL and audience.everyone_can_read


def _body(item, *, limit, sensitive, deny_names, rules=()) -> str | None:
    """The text checks shared by every kind and layer."""
    text = item.body
    nfkc = _nfkc(text)
    if len(nfkc) > limit:
        return "too_long"
    straight = _straight(text)
    if any(char in QUOTES for char in text + nfkc) or _PAIRED.search(straight):
        return "quote"
    folded = straight.casefold()
    if INSTRUCTION.search(folded) or PERMISSION.search(folded):
        return "instruction_like"
    for pattern, reason in rules:
        if pattern.search(folded):
            return reason
    if privacy.redact(text) != text or privacy.redact(nfkc) != nfkc:  # a credential: the one sensitive rule Fri's code can run
        return "sensitive_topic"
    if sensitive is None:
        return "denylist_unavailable"
    if sensitive(text) or sensitive(nfkc) or sensitive(straight):
        return "sensitive_topic"
    if any(re.search(rf"(?<![^\W_]){re.escape(name)}(?![^\W_])", folded)
           for name in filter(None, (_norm(n).strip() for n in deny_names))):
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
    """A curator merge: like with like, the narrowest audience, exactly the parts' sources, never longer-lived."""
    replaced = tuple(replaced)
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
    if frozenset().union(*(r.sources for r in replaced)) != frozenset(item.sources):
        return "merge_sources"  # exactly the parts' sources: none dropped, none added
    dated = [r.expires for r in replaced if r.expires is not None]
    if dated and (item.expires is None or item.expires > min(dated)):
        return "merge_expiry"
    return None


def _checked(item, replaced, check) -> str | None:
    return (_merge(item, replaced) if replaced else None) or _reach(item) or check()


def people(item, replaced=(), *, sensitive=None, deny_names=frozenset(), fri_id=None) -> str | None:
    replaced = tuple(replaced)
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
        if _no_fri(fri_id):  # without it Fri's own reply would count as another member
            return "fri_id_missing"
        if any(s.ref.kind == "message" and s.author is None for s in item.sources):
            return "other_author"  # an unattributed message may be someone else's
        authors = _authors(item.sources, fri_id=fri_id)  # a bit's sources include Fri's own reply
        subject = _uid(item.subject)
        if authors - {subject}:
            return "other_author"
        if subject not in authors:
            return "not_subjects_own"
        if not all(_public(s) for s in item.sources):
            return "source_not_public"
        return _body(item, limit=LIMITS[kind], sensitive=sensitive, deny_names=deny_names)

    return _checked(item, replaced, check)


def lore(item, replaced=(), *, sensitive=None, deny_names=frozenset(), fri_id=None) -> str | None:
    replaced = tuple(replaced)

    def check():
        if item.audience.kind is not Kind.SERVER:
            return "lore_audience"
        if not all(_public(s) for s in item.sources):
            return "source_not_public"
        if _no_fri(fri_id):  # without it Fri would count toward the three authors
            return "fri_id_missing"
        if len(_authors(item.sources, fri_id=fri_id)) < 3:
            return "lore_support"
        if not _spans_a_day(item.sources, fri_id):
            return "lore_span"
        return _body(item, limit=LIMITS["lore"], sensitive=sensitive, deny_names=deny_names)

    return _checked(item, replaced, check)


def self_model(item, replaced=(), *, sensitive=None, deny_names=frozenset(),
               fri_id=None) -> str | None:
    replaced = tuple(replaced)
    rules = ((RULE, "instruction_like"), (AUTHORITY, "authority_claim"), (TRAIT, "trait"),
             (HUMAN_LIFE, "human_life"))
    return _checked(item, replaced, lambda: _body(
        item, limit=LIMITS["self"], sensitive=sensitive, deny_names=deny_names, rules=rules))


def register(policy, *, sensitive: Callable[[str], bool] | None = None,
             deny_names: Callable[[], Collection[str]] = frozenset, fri_id=None) -> None:
    """Register the three layer checks. `deny_names()` returns the member names to keep out,
    read at each write. `fri_id` is Fri's own user id: Fri's own messages on a bit or lore row
    are not a member's. Without `sensitive`, every row is refused (`denylist_unavailable`)."""
    for layer, check in (("people", people), ("lore", lore), ("self", self_model)):
        policy.register(layer, lambda item, replaced, check=check: check(
            item, replaced, sensitive=sensitive, deny_names=deny_names(), fri_id=fri_id))
