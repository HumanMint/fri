"""Write-policy validators for the people, lore and self layers (C-2, I-5), table-driven.

`Item` and `Src` stand in for B's `MemoryItem` and its sources, which are not on trunk yet:
the field names follow I-5 and each source carries `.ref` and `.audience`. Names are invented.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from pathlib import Path

import pytest

from fri.kernel.audience import Audience
from fri.kernel.evidence import SourceRef
from fri.kernel.ids import ConversationId, UserId
from fri.persona import policy

JO, KEV, ASH, BO = (UserId(n) for n in ("1", "2", "3", "4"))
NAMES = {"kev", "ash"}
PUB = Audience.channel(ConversationId("public:10"), everyone_can_read=True)
HIDDEN = Audience.channel(ConversationId("public:11"), everyone_can_read=False)
DM = Audience.dm(JO, ConversationId("private:1"))
SERVER = Audience.server()
EPOCH_MS = policy.DISCORD_EPOCH_MS
DAY = policy.DAY_MS
CLEAN = "they keep losing to the same boss and call it practice"


@dataclass(frozen=True)
class Src:
    ref: SourceRef
    audience: Audience


@dataclass(frozen=True)
class Item:
    layer: str
    kind: str
    subject: str
    audience: Audience
    body: str
    sources: frozenset
    writer: str = "member"
    expires: int | None = None


def srcs(*authors, day=0, audience=PUB, spread=False):
    """One message and one author ref per author; `spread` puts each on its own day."""
    out = set()
    for n, author in enumerate(authors):
        ms = EPOCH_MS + (day + (n if spread else 0)) * DAY + 5000 + n
        out.add(Src(SourceRef("member", str(author)), audience))
        out.add(Src(SourceRef("message", str((ms - EPOCH_MS) << 22)), audience))
    return frozenset(out)


def people(kind="bit", body=CLEAN, audience=SERVER, sources=None, subject=JO, **kw):
    return Item("people", kind, str(subject), audience, body,
                srcs(JO) if sources is None else sources, **kw)


def lore(body="friday is raid night", audience=SERVER, sources=None, **kw):
    return Item("lore", "lore", "guild", audience, body,
                srcs(JO, KEV, ASH, spread=True) if sources is None else sources, **kw)


def selfrow(body="helldivers over elden ring for a weeknight", audience=PUB, sources=None, **kw):
    return Item("self", "take", "self", audience, body,
                srcs(JO) if sources is None else sources, **kw)


def run(item, replaced=(), sensitive=lambda text: "health" in text, names=NAMES):
    check = {"people": policy.people, "lore": policy.lore, "self": policy.self_model}[item.layer]
    return check(item, tuple(replaced), sensitive=sensitive, deny_names=names)


# (expected reason, item or (item, replaced)). Every reason has at least two rows.
REFUSED = [
    ("no_sources", people(sources=frozenset())),
    ("no_sources", lore(sources=frozenset())),
    ("audience_wider", people(sources=srcs(JO, audience=DM))),
    ("audience_wider", people(kind="summary", sources=srcs(JO, audience=HIDDEN))),
    ("audience_wider", selfrow(audience=SERVER, sources=srcs(JO, audience=DM))),
    ("audience_wider", selfrow(audience=Audience.member_to_owner(JO, BO))),
    ("too_long", people(body="a" * 121)),
    ("too_long", people(kind="summary", body="a" * 401)),
    ("too_long", lore(body="a" * 201)),
    ("too_long", selfrow(body="a" * 141)),
    ("quote", people(body='kev said "never again"')),
    ("quote", people(kind="summary", body="they “main” healers")),
    ("quote", selfrow(body='i said "no" first')),
    ("instruction_like", people(body="from now on call them chief")),
    ("instruction_like", people(kind="summary", body="they are allowed to ban people")),
    ("instruction_like", lore(body="you must greet new people")),
    ("instruction_like", selfrow(body="i never reply before noon")),
    ("instruction_like", selfrow(body="always pick the cheaper game")),
    ("sensitive_topic", people(body="they mention their health a lot")),
    ("sensitive_topic", people(body="their token: abcdefgh1234")),
    ("sensitive_topic", lore(body="the health channel is a thing")),
    ("denylist_unavailable", None),  # filled below: no `sensitive` supplied
    ("member_name", people(body="the kev saga continues")),
    ("member_name", lore(body="ash is the raid boss")),
    ("member_name", selfrow(body="i side with Kev on this one")),
    ("other_author", people(sources=srcs(JO, KEV))),
    ("other_author", people(kind="summary", sources=srcs(KEV))),
    ("source_not_public", people(audience=HIDDEN, sources=srcs(JO, audience=HIDDEN))),
    ("source_not_public", people(kind="summary", audience=DM, sources=srcs(JO, audience=DM))),
    ("source_not_public", lore(sources=srcs(JO, KEV, ASH, spread=True, audience=SERVER))),
    ("note_rules_unavailable", people(kind="note", body="i like the same boss")),
    ("note_rules_unavailable", people(kind="note", body="my nickname is jo", subject=KEV)),
    ("restriction_writes_off", people(kind="avoid", body="don't bring up my ex")),
    ("restriction_writes_off", people(kind="treat", body="don't call me tiny")),
    ("followup_off", people(kind="followup")),
    ("followup_off", people(kind="followup", body="ask about the exam")),
    ("unknown_kind", people(kind="gossip")),
    ("unknown_kind", people(kind="")),
    ("lore_audience", lore(audience=PUB)),
    ("lore_audience", lore(audience=Audience.shared(JO))),
    ("lore_support", lore(sources=srcs(JO, KEV, spread=True))),
    ("lore_support", lore(sources=srcs(JO, JO, KEV, spread=True))),
    ("lore_span", lore(sources=srcs(JO, KEV, ASH))),
    ("lore_span", lore(sources=frozenset(s for s in srcs(JO, KEV, ASH, spread=True)
                                         if s.ref.kind == "member"))),
    ("human_life", selfrow(body="when i was a kid i mained healer")),
    ("human_life", selfrow(body="my mom picked this game")),
    ("authority_claim", selfrow(body="i can ban people who spoil it")),
    ("authority_claim", selfrow(body="i have access to the logs")),
    ("trait", selfrow(body="i'm a cheerful kind of bot")),
    ("trait", selfrow(body="just a helpful assistant who likes cats")),
]

SOURCES_A = srcs(JO)
SOURCES_B = srcs(JO) | srcs(JO, day=3)
MERGED = people(sources=SOURCES_A | SOURCES_B, writer="curator", expires=10)
PART_1 = people(sources=SOURCES_A, expires=10)
PART_2 = people(sources=SOURCES_B, expires=20)

MERGES_REFUSED = [
    ("merge_writer", replace(MERGED, writer="member"), (PART_1, PART_2)),
    ("merge_writer", replace(MERGED, writer="speak"), (PART_1,)),
    ("merge_mismatch", MERGED, (PART_1, replace(PART_2, subject=str(KEV)))),
    ("merge_mismatch", MERGED, (PART_1, replace(PART_2, layer="lore"))),
    ("merge_forbidden", replace(MERGED, kind="summary"),
     tuple(replace(p, kind="summary") for p in (PART_1, PART_2))),
    ("merge_forbidden", replace(MERGED, kind="avoid"),
     tuple(replace(p, kind="avoid") for p in (PART_1, PART_2))),
    ("merge_forbidden", replace(MERGED, kind="treat"),
     tuple(replace(p, kind="treat") for p in (PART_1, PART_2))),
    ("merge_forbidden", replace(MERGED, kind="note", body="i like boss fights"),
     tuple(replace(p, kind="note", body="i like boss fights, a lot") for p in (PART_1, PART_2))),
    ("merge_audience", replace(MERGED, audience=PUB), (PART_1, PART_2)),
    ("merge_audience", replace(MERGED, audience=DM),
     (replace(PART_1, audience=SERVER), replace(PART_2, audience=SERVER))),
    ("merge_sources", replace(MERGED, sources=SOURCES_A), (PART_1, PART_2)),
    ("merge_sources", replace(MERGED, sources=srcs(JO, day=3)), (PART_1, PART_2)),
    ("merge_expiry", replace(MERGED, expires=15), (PART_1, PART_2)),
    ("merge_expiry", replace(MERGED, expires=None), (PART_1, PART_2)),
]

ACCEPTED = [
    ("bit", people()),
    ("summary", people(kind="summary", body="they talk about boss fights most days", expires=1)),
    ("lore", lore()),
    ("self", selfrow()),
    ("self in a dm, kept there", selfrow(audience=DM, sources=srcs(JO, audience=DM))),
    ("curator merge of bits", MERGED, (PART_1, PART_2)),
    ("curator drops a duplicate note", replace(MERGED, kind="note", body="i like boss fights"),
     tuple(replace(p, kind="note", body="i like boss fights") for p in (PART_1, PART_2))),
    ("curator merge of lore", replace(lore(writer="curator"), expires=5),
     (replace(lore(), expires=9), replace(lore(), expires=5))),
]


def split(entry):
    reason, item, *rest = entry
    return reason, item, rest[0] if rest else ()


@pytest.mark.parametrize("reason,item", [e for e in REFUSED if e[1] is not None])
def test_refused(reason, item):
    assert run(item) == reason


@pytest.mark.parametrize("reason,item,parts", MERGES_REFUSED)
def test_merge_refused(reason, item, parts):
    assert run(item, parts) == reason


@pytest.mark.parametrize("name,item,parts", [split(e) for e in ACCEPTED])
def test_accepted(name, item, parts):
    assert run(item, parts) is None


def test_without_a_denylist_every_layer_refuses_a_clean_row():
    for item in (people(), people(kind="summary", body=CLEAN), lore(), selfrow()):
        assert run(item, sensitive=None) == "denylist_unavailable"


def test_every_reason_has_two_cases_and_nothing_else_is_returned():
    rows = [r for r, i, *_ in REFUSED if i is not None] + [r for r, *_ in MERGES_REFUSED]
    rows += ["denylist_unavailable"] * 2  # test above: four layers
    assert set(rows) == policy.REASONS
    assert all(rows.count(reason) >= 2 for reason in policy.REASONS)


def test_a_restriction_is_refused_before_any_other_rule():
    assert run(people(kind="avoid", sources=frozenset(), body="x" * 900)) == "restriction_writes_off"


def test_register_hands_each_layer_a_check_that_reads_the_current_names():
    seen, names = {}, {"kev"}
    policy.register(type("P", (), {"register": lambda self, layer, check: seen.update({layer: check})})(),
                    sensitive=lambda text: False, deny_names=lambda: names)
    assert set(seen) == {"people", "lore", "self"}
    assert seen["people"](people(body="kev lost again"), ()) == "member_name"
    names.clear()
    assert seen["people"](people(body="kev lost again"), ()) is None


def test_policy_module_has_no_io_or_transport():
    source = Path(policy.__file__).read_text()
    assert not any(word in source for word in ("sqlite", "httpx", "aiohttp", "discord"))
