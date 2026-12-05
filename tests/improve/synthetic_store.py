"""The synthetic adapter for the signal ledger: in-memory, in the shape of A's M2 domain methods."""
# shortcut: in-memory until A's writer and signals table land (D-011)

from dataclasses import dataclass

from fri.improve import signals
from fri.improve.signals import Kind, Labels, Rate, Scope
from fri.kernel import epochs
from fri.kernel.audience import Audience
from fri.kernel.audience import Kind as AudienceKind
from fri.kernel.evidence import Readable, ReadSet, SourceRef

DAY = 86400


@dataclass(frozen=True)
class Row:
    id: str
    kind: Kind
    labels: tuple  # (field, text) pairs
    polarity: str
    subject: str | None
    scope: Scope
    sources: frozenset[SourceRef]
    class_key: str
    at: float


class SyntheticStore:
    def __init__(self):
        self.rows: dict[str, Row] = {}
        self.turns: dict[tuple, int] = {}
        self.mutations = []

    async def commit(self, mutation):
        self.mutations.append(mutation)
        p = mutation.payload
        found = {f: v for f, v in p['labels'].items()}
        labels = Labels(**{f: (v.value if f in ('tool',) else v) for f, v in found.items()})
        sources = mutation.read_set.refs
        key = signals.class_key(p['kind'], labels, p['polarity'])
        sid = signals.signal_id(p['kind'], sources, key)
        self.rows.setdefault(sid, Row(sid, p['kind'], tuple((f, v.value) for f, v in found.items()),
                                      p['polarity'].value, p['subject'], p['scope'], sources, key, p['at']))
        return sid

    async def bump_turn(self, day, scope, kind):
        self.turns[(day, scope, kind)] = self.turns.get((day, scope, kind), 0) + 1

    def turn_counts(self, day, scope, kind=None):
        return sum(n for (d, s, k), n in self.turns.items() if d == day and s == scope and kind in (None, k))

    async def count(self, class_key, *, since, until, scope=None, subject=None):
        rows = [r for r in self.rows.values() if r.class_key == class_key and since <= r.at < until
                and scope in (None, r.scope) and subject in (None, r.subject)]
        sources = frozenset().union(*(r.sources for r in rows))
        eligible = sum(n for (d, s, _), n in self.turns.items()
                       if since // DAY <= d <= until // DAY and scope in (None, s))
        members = len({r.subject for r in rows if r.subject is not None and r.kind is not Kind.REACTION})
        read_set = ReadSet({(s, epochs.current(s)) for s in sources})
        audience = Audience(AudienceKind.SERVER)

        def number(n):
            return Readable(n, sources, audience, read_set)

        return Rate(number(len(rows)), number(eligible), number(members))

    def prune(self, now):
        old = [i for i, r in self.rows.items() if r.at < now - signals.RETENTION]
        for i in old:
            del self.rows[i]

    def delete_by_sources(self, refs):
        gone = [r for r in self.rows.values() if r.sources & refs]
        for r in gone:
            del self.rows[r.id]
        return frozenset().union(*(r.sources & refs for r in gone))

    def delete_by_subject(self, user):
        gone = [r for r in self.rows.values() if r.subject == user]
        for r in gone:
            del self.rows[r.id]
        return frozenset().union(*(r.sources for r in gone))
