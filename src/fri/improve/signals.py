"""The signal ledger (I-7): labels about what happened, never what anyone said.

A signal is closed enums, closed labels, a typed member ID and `SourceRef`s: no free-text field. `emit`
never fails or delays a turn. The sources travel as the write's read set, so the kernel's commit check
and a withdrawal both see them. Until A's writer and `signals` table land (D-011) the store is a
synthetic adapter (`tests/improve/synthetic_store.py`); nothing here imports `fri.state`.
"""

import asyncio
import enum
import hashlib
import inspect
import logging
import re
from dataclasses import dataclass
from typing import Any, Callable, NewType

from fri.kernel import epochs, now
from fri.kernel.audience import Audience
from fri.kernel.audience import Kind as AudienceKind
from fri.kernel.evidence import Mutation, Readable, ReadSet, SourceRef, seal
from fri.kernel.ids import UserId

from .labels import ENUMS, TOOL_NAME, closed_label

LOG = logging.getLogger(__name__)
RETENTION = 30 * 86400  # seconds; the adapter's `prune` uses it
TIMEOUT = 0.5  # seconds a store call may take before the signal is dropped
SignalId = NewType('SignalId', str)


class Kind(enum.Enum):
    REPLY_CHECK = 'reply_check'
    CORRECTION = 'correction'
    REASK = 'reask'
    IGNORED = 'ignored'
    TOOL_FAILED = 'tool_failed'
    TOOL_UNCERTAIN = 'tool_uncertain'
    TOOL_REJECTED = 'tool_rejected'
    CLAIM_UNVERIFIED = 'claim_unverified'
    BUDGET_HIT = 'budget_hit'
    PROVIDER_ERROR = 'provider_error'
    MEMORY_WITHDRAWN = 'memory_withdrawn'
    MEMORY_USED = 'memory_used'
    ROUTER_MISS = 'router_miss'
    FLAT_RETRY = 'flat_retry'
    ARGS_INVALID = 'args_invalid'
    GENE_CONTROL_FAILED = 'gene_control_failed'
    EVAL_MISS = 'eval_miss'
    EXPLICIT_FEEDBACK = 'explicit_feedback'
    REACTION = 'reaction'


class Polarity(enum.Enum):
    NEG = 'neg'
    POS = 'pos'


class Scope(enum.Enum):
    PUBLIC = 'public'
    PRIVATE = 'private'
    OWNER = 'owner'
    SYSTEM = 'system'


@dataclass(frozen=True)
class Labels:
    """Every field optional and, when present, a member of its closed list (`tool`: a registered name)."""

    category: Any = None
    topic: Any = None
    fix: Any = None
    severity: Any = None
    outcome: Any = None
    tool: str | None = None

    def __post_init__(self) -> None:
        for field in ENUMS:
            object.__setattr__(self, field, closed_label(field, getattr(self, field)))
        if self.tool is not None and not (type(self.tool) is str and TOOL_NAME.fullmatch(self.tool)):
            raise ValueError('not a tool name')


@dataclass(frozen=True)
class Rate:
    """Readable numbers built by the store, each carrying the counted signals' sources (C-2)."""

    count: Readable
    eligible: Readable
    members: Readable


def class_key(kind: Kind, labels: Labels, polarity: Polarity | None = None) -> str:
    """The cluster key. A reaction's class includes its polarity: it has no other label."""
    parts = [kind.value]
    parts += [f'{f}={getattr(labels, f).value}' for f in ENUMS if f != 'severity' and getattr(labels, f)]
    if labels.tool:
        parts.append(f'tool={labels.tool}')
    if kind is Kind.REACTION and polarity:
        parts.append(polarity.value)
    return ':'.join(parts)


def signal_id(kind: Kind, sources: frozenset[SourceRef], key: str) -> SignalId:
    """Idempotent per `(kind, sorted sources)`; a reaction per `(kind, message, class)`."""
    base = [kind.value, *sorted(f'{s.kind}:{s.id}' for s in sources)]
    if kind is Kind.REACTION:
        base.append(key)
    return SignalId(hashlib.sha256('\n'.join(base).encode()).hexdigest()[:16])


@dataclass
class _Config:
    store: Any
    collecting: Callable[[], bool]
    memory_on: Callable[[UserId], Any]
    tools: type[enum.Enum]  # the registered tool names, as a closed enum
    timeout: float


_config: _Config | None = None


def wire(store, *, collecting: Callable[[], bool], memory_on: Callable[[UserId], Any],
            tools: frozenset[str] = frozenset(), timeout: float = TIMEOUT) -> None:
    """Wire the store and the two switches. `collecting` is the one signal-collection switch (off by
    default: nothing installed means off); `memory_on(user)` is the subject's memory setting; `tools`
    are I-4's registered names."""
    global _config
    if not all(type(n) is str and TOOL_NAME.fullmatch(n) for n in tools):
        raise ValueError('not a tool name')
    _config = _Config(store, collecting, memory_on, enum.Enum('Tool', {n: n for n in sorted(tools)}), timeout)


def unwire() -> None:
    global _config
    _config = None


_SOURCE_ID = re.compile(r'[0-9A-Za-z_:.-]{1,80}')


def _audience(scope: Scope, subject: UserId | None) -> Audience:
    if scope in (Scope.PUBLIC, Scope.SYSTEM):
        return Audience(AudienceKind.SERVER)
    if subject is None:
        raise ValueError('a private or owner signal needs its subject')
    return Audience(AudienceKind.OWN if scope is Scope.PRIVATE else AudienceKind.OWNER, member=subject)


def _validated(kind, labels, polarity, subject, scope, sources, tools) -> frozenset[SourceRef]:
    """Refuse anything that isn't a typed, closed value; raises, and the caller logs the type only."""
    if type(kind) is not Kind or type(polarity) is not Polarity or type(scope) is not Scope:
        raise TypeError('kind, polarity and scope are enums')
    if type(labels) is not Labels:
        raise TypeError('labels are Labels')
    for field in ENUMS:  # a Labels built around its own validation
        value = getattr(labels, field)
        if value is not None and type(value) is not ENUMS[field]:
            raise ValueError('not a closed label')
    if labels.tool is not None and (type(labels.tool) is not str or labels.tool not in tools._value2member_map_):
        raise ValueError('not a registered tool')
    if subject is not None and type(subject) is not UserId:
        raise TypeError('subject is a UserId')
    if (type(sources) is not frozenset or not sources
            or not all(type(s) is SourceRef and _SOURCE_ID.fullmatch(s.id) for s in sources)):
        raise ValueError('sources are SourceRefs')
    return sources


async def _emit(cfg: _Config, kind, labels, polarity, subject, scope, sources) -> SignalId | None:
    if not cfg.collecting():
        return None
    sources = _validated(kind, labels, polarity, subject, scope, sources, cfg.tools)
    if subject is not None:
        on = cfg.memory_on(subject)
        if (await on if inspect.isawaitable(on) else on) is not True:
            return None
    payload = {'kind': kind, 'labels': {f: v for f in (*ENUMS, 'tool') if (v := getattr(labels, f)) is not None},
               'polarity': polarity, 'subject': subject, 'scope': scope, 'at': now()}
    if labels.tool is not None:
        payload['labels']['tool'] = cfg.tools(labels.tool)
    sealed, _, _ = seal(payload)
    mutation = Mutation('signal', _audience(scope, subject), sealed,
                        ReadSet({(s, epochs.current(s)) for s in sources}))
    await cfg.store.commit(mutation)  # stands in for kernel.sinks.commit until M2
    return signal_id(kind, sources, class_key(kind, labels, polarity))


async def emit(kind: Kind, *, labels: Labels, polarity: Polarity, subject: UserId | None, scope: Scope,
               sources: frozenset[SourceRef], ctx=None) -> SignalId | None:
    """Store one signal. Returns its id, or `None` when collection is off, the subject's memory is off, the
    arguments aren't closed values, or the store fails or takes longer than `TIMEOUT`. A signal never costs
    a reply: nothing is raised, and a failure is logged by exception type only. `ctx` is B's turn context."""
    cfg = _config
    if cfg is None:
        return None
    try:
        return await asyncio.wait_for(_emit(cfg, kind, labels, polarity, subject, scope, sources), cfg.timeout)
    except Exception as exc:
        LOG.warning('signal not stored: %s', type(exc).__name__)
        return None


async def rates(class_key: str, *, since: float, until: float, scope: Scope | None = None,
                subject: UserId | None = None) -> Rate:
    """Count, eligible turns and distinct members for a class in `[since, until)`, built by the store."""
    if _config is None:
        raise RuntimeError('signals are not installed')
    if scope is not None and type(scope) is not Scope:
        raise TypeError('scope is a Scope')
    if subject is not None and type(subject) is not UserId:
        raise TypeError('subject is a UserId')
    return await _config.store.count(class_key, since=since, until=until, scope=scope, subject=subject)


class WithdrawalKind(enum.Enum):
    WITHDRAW_TURN = 'withdraw_turn'
    WITHDRAW_SAVED = 'withdraw_saved'
    WITHDRAW_CHANNEL = 'withdraw_channel'
    ERASE_MEMBER = 'erase_member'
    MEMORY_OFF = 'memory_off'
    REMOVE_NOTE = 'remove_note'
    CLEAR_SUMMARY = 'clear_summary'
    NARROW_CONSENT = 'narrow_consent'
    CLEAR_MEMBER_GROWTH = 'clear_member_growth'
    PAUSE = 'pause'


@dataclass(frozen=True)  # shortcut: until I-1's withdrawal type lands at M2
class Withdrawal:
    kind: WithdrawalKind
    refs: frozenset[SourceRef] = frozenset()  # derived_ids(withdrawal): every ref it makes unreadable
    user: UserId | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, 'refs', frozenset(self.refs))
        if type(self.kind) is not WithdrawalKind:
            raise TypeError('kind is a WithdrawalKind')
        if self.kind in BY_SUBJECT and type(self.user) is not UserId:
            raise ValueError('an erasure names its member')


BY_SUBJECT = frozenset({WithdrawalKind.ERASE_MEMBER, WithdrawalKind.MEMORY_OFF})


def on_withdrawal(withdrawal: Withdrawal) -> frozenset[SourceRef]:
    """Runs inside the withdrawal's transaction (D registers it with `writer.on_withdrawal` at M2): deletes the
    signals whose sources it covers, and for an erasure every signal of that subject; returns the refs removed.
    It raises rather than leave a signal behind, so the transaction rolls back."""
    if _config is None or withdrawal.kind is WithdrawalKind.PAUSE:
        return frozenset()
    store = _config.store
    removed = store.delete_by_sources(withdrawal.refs) if withdrawal.refs else frozenset()
    if withdrawal.kind in BY_SUBJECT:
        removed |= store.delete_by_subject(withdrawal.user)
    return removed


# the emoji map is closed; an unmapped emoji stores nothing
EMOJI = {'\U0001F44D': Polarity.POS, '❤': Polarity.POS, '\U0001F602': Polarity.POS,
         '\U0001F525': Polarity.POS, '\U0001F44E': Polarity.NEG, '\U0001F621': Polarity.NEG,
         '\U0001F644': Polarity.NEG, '\U0001F612': Polarity.NEG}


async def reaction_signal(message_ref: SourceRef, emoji: str, *, channel_readable_by_everyone: bool,
                          reactor_is_bot: bool, reactor_is_fri: bool, reactor_memory_on: bool) -> SignalId | None:
    """A reaction on Fri's own message. Nothing is stored unless the channel is readable by everyone and the
    reactor is a member (not a bot, not Fri) with memory on: all checked before any write. No reactor ID and no
    emoji reaches the row, a source, a log line or a counter."""
    polarity = EMOJI.get(emoji.replace('️', '')) if type(emoji) is str else None
    if (polarity is None or channel_readable_by_everyone is not True or reactor_is_bot is not False
            or reactor_is_fri is not False or reactor_memory_on is not True):
        return None
    return await emit(Kind.REACTION, labels=Labels(), polarity=polarity, subject=None, scope=Scope.PUBLIC,
                      sources=frozenset({message_ref}))
