"""The signal ledger (I-7): labels about what happened, never what anyone said.

A signal is closed enums, closed labels, a typed member ID and `SourceRef`s: no free-text field. `emit`
only queues (one bounded queue, one worker), so it never fails or delays a turn. The sources travel as the write's read set, so the kernel's commit check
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
from typing import Any, Awaitable, Callable, NewType

from fri.kernel import epochs, now
from fri.kernel.audience import Audience
from fri.kernel.audience import Kind as AudienceKind
from fri.kernel.evidence import Mutation, Readable, ReadSet, SourceRef, seal
from fri.kernel.ids import UserId

from .labels import ENUMS, TOOL_NAME, closed_label

LOG = logging.getLogger(__name__)
RETENTION = 30 * 86400  # seconds; the adapter's `prune` uses it
TIMEOUT = 0.5  # seconds the worker gives one queued signal (memory check and store) before it moves on
MAXSIZE = 1000  # queued signals; beyond it a signal is dropped
BOUND = 5.0  # seconds `flush` and `shutdown` wait before giving up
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
    memory_on: Callable[[UserId], Awaitable[bool]]
    tools: type[enum.Enum]  # the registered tool names, as a closed enum
    timeout: float
    queue: asyncio.Queue | None = None  # made with the worker, on the first `emit` that has a running loop
    worker: asyncio.Task | None = None


_config: _Config | None = None


def wire(store, *, collecting: Callable[[], bool], memory_on: Callable[[UserId], Awaitable[bool]],
            tools: frozenset[str] = frozenset(), timeout: float = TIMEOUT) -> None:
    """Wire the store and the two switches. `collecting` is the one signal-collection switch (off by
    default: nothing installed means off); `memory_on(user)` is the subject's memory setting, a coroutine
    function; `tools`
    are I-4's registered names."""
    global _config
    if not inspect.iscoroutinefunction(memory_on):  # a synchronous check would block the loop
        raise TypeError('memory_on is a coroutine function')
    if not all(type(n) is str and TOOL_NAME.fullmatch(n) for n in tools):
        raise ValueError('not a tool name')
    _config = _Config(store, collecting, memory_on, enum.Enum('Tool', {n: n for n in sorted(tools)}), timeout)


def unwire() -> None:
    """Cancels the worker and discards anything still queued. It never waits; `shutdown` is its bounded async
    counterpart for an orderly stop."""
    global _config
    cfg, _config = _config, None
    if cfg is not None and cfg.worker is not None and not cfg.worker.done():
        try:
            cfg.worker.cancel()
        except RuntimeError:  # its loop is already closed: nothing is left to cancel
            pass


_SNOWFLAKE = re.compile(r'[1-9][0-9]{0,24}')  # canonical: one spelling per ID, so a withdrawal's ref matches
# A source is an ID and nothing else. `turn`: the stored turn's integer row ID in its canonical decimal
# spelling (SQLite, at most 19 digits); `message`: a Discord snowflake; `synthetic`: D-033's eval-case shape
# `<suite>/<case>@<revision>`.
_SOURCE_ID = {'turn': re.compile(r'0|[1-9][0-9]{0,18}'), 'message': _SNOWFLAKE,
              'synthetic': re.compile(r'[a-z0-9_-]{1,40}/[a-z0-9_-]{1,60}@[0-9a-f]{7,40}')}


def _audience(scope: Scope, subject: UserId | None) -> Audience:
    if scope in (Scope.PUBLIC, Scope.SYSTEM):
        return Audience(AudienceKind.SERVER)
    if subject is None:
        raise ValueError('a private or owner signal needs its subject')
    return Audience(AudienceKind.OWN if scope is Scope.PRIVATE else AudienceKind.OWNER, member=subject)


def _source_ok(ref) -> bool:
    """Exact types first, so a str subclass is refused before it is hashed or matched."""
    return (type(ref) is SourceRef and type(ref.kind) is str and type(ref.id) is str
            and ref.kind in _SOURCE_ID and _SOURCE_ID[ref.kind].fullmatch(ref.id) is not None)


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
    # a UserId is a str built from str(value), so its own characters are matched, not its constructor's input
    if subject is not None and (type(subject) is not UserId or not _SNOWFLAKE.fullmatch(subject)):
        raise TypeError('subject is a UserId')
    if type(sources) is not frozenset or not sources or not all(_source_ok(s) for s in sources):
        raise ValueError('sources are SourceRefs')
    kinds = {s.kind for s in sources}
    if 'synthetic' in kinds and (kind is not Kind.EVAL_MISS or kinds != {'synthetic'}):
        raise ValueError('synthetic sources are for eval misses alone')  # D-033
    if kind is Kind.REACTION and (subject is not None or scope is not Scope.PUBLIC or len(sources) != 1
                                  or kinds != {'message'}):
        raise ValueError('a reaction is public, subjectless and holds one message')
    return sources


def _mutation(cfg: _Config, kind, labels, polarity, subject, scope, observed) -> Mutation:
    payload = {'kind': kind, 'labels': {f: v for f in (*ENUMS, 'tool') if (v := getattr(labels, f)) is not None},
               'polarity': polarity, 'subject': subject, 'scope': scope, 'at': now()}
    if labels.tool is not None:
        payload['labels']['tool'] = cfg.tools(labels.tool)
    sealed, _, _ = seal(payload)
    return Mutation('signal', _audience(scope, subject), sealed, ReadSet(observed))


def _warn(text: str) -> None:
    """Logs a type-only line. Called outside any `except`, so no exception is active to chain, and a failing
    handler (closed stream, missing directory) can neither end the caller nor carry anything."""
    try:
        LOG.warning('%s', text)
    except Exception:
        pass


async def _drain(cfg: _Config, queue: asyncio.Queue) -> None:
    """The one worker: one item at a time, each bounded by `cfg.timeout`. An item's failure, a
    `CancelledError` from the store included, costs that item only; the worker's own cancellation ends it."""
    me = asyncio.current_task()
    while True:
        mutation, subject = await queue.get()
        failure = None
        try:
            async with asyncio.timeout(cfg.timeout):
                if subject is None or await cfg.memory_on(subject) is True:
                    # the store checks the epochs sampled at emit and refuses a stale write
                    await cfg.store.commit(mutation)
        except (Exception, asyncio.CancelledError) as exc:
            failure = type(exc).__name__
        if me.cancelling():  # ended by cancel, whatever the store raised while it was
            raise asyncio.CancelledError
        queue.task_done()
        if failure:
            _warn(f'signal not stored: {failure}')


def _queue(cfg: _Config, loop: asyncio.AbstractEventLoop) -> asyncio.Queue:
    """The worker starts lazily; a worker that ended (its loop closed) is replaced and its queue dropped."""
    if cfg.worker is None or cfg.worker.done() or cfg.worker.get_loop() is not loop:
        cfg.queue = asyncio.Queue(MAXSIZE)
        cfg.worker = loop.create_task(_drain(cfg, cfg.queue))
    return cfg.queue


async def emit(kind: Kind, *, labels: Labels, polarity: Polarity, subject: UserId | None, scope: Scope,
               sources: frozenset[SourceRef], ctx=None) -> SignalId | None:
    """Queue one signal for writing. It never waits: there is no `await` in the body. Returns its id once the
    signal is queued, which means *accepted for writing*, not stored: the worker may still drop it (the
    subject's memory is off, the epochs moved, the store failed or is slow). Returns `None` when collection is
    off, no loop is running, the arguments aren't closed values, or the queue is full (the signal is dropped,
    by design: a signal is best-effort and never costs a reply). Nothing is raised; a failure is logged by
    exception type only. `ctx` is B's turn context."""
    cfg = _config
    if cfg is None:
        return None
    failure = None
    try:
        if not cfg.collecting():
            return None
        sources = _validated(kind, labels, polarity, subject, scope, sources, cfg.tools)
        observed = {(s, epochs.current(s)) for s in sources}  # sampled now: the store checks them again
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return None
        item = (_mutation(cfg, kind, labels, polarity, subject, scope, observed), subject)
        _queue(cfg, loop).put_nowait(item)
        return signal_id(kind, sources, class_key(kind, labels, polarity))
    except asyncio.QueueFull:
        failure = 'signal dropped: queue full'
    except Exception as exc:
        failure = f'signal not stored: {type(exc).__name__}'
    _warn(failure)
    return None


async def flush(bound: float | None = None) -> None:
    """Waits until everything queued has been handled, the worker has ended, or `bound` (default `BOUND`)
    seconds have passed, for tests and an orderly shutdown. Never raises into its caller (its own
    cancellation aside); giving up logs the type only."""
    cfg = _config
    try:
        if cfg is not None and cfg.worker is not None and cfg.worker.get_loop() is asyncio.get_running_loop():
            join = asyncio.ensure_future(cfg.queue.join())
            await asyncio.wait({join, cfg.worker}, timeout=BOUND if bound is None else bound,
                               return_when=asyncio.FIRST_COMPLETED)
            gave_up = not join.done() and not cfg.worker.done()
            join.cancel()
            if gave_up:
                _warn('signal flush gave up: TimeoutError')
    except Exception:
        pass


async def shutdown(bound: float | None = None) -> None:
    """`unwire()`, then waits at most `bound` seconds (default `BOUND`) for the cancelled worker to end. A
    store that swallows the first cancel gets a second one at the half-way point. Never raises into its caller
    (its own cancellation aside); giving up logs the type only."""
    cfg = _config
    unwire()
    worker = cfg.worker if cfg is not None else None
    try:
        if worker is None or worker.done() or worker.get_loop() is not asyncio.get_running_loop():
            return
        half = (BOUND if bound is None else bound) / 2
        await asyncio.wait({worker}, timeout=half)
        if not worker.done():
            worker.cancel()
            await asyncio.wait({worker}, timeout=half)
        if not worker.done():
            _warn('signal worker still running at shutdown: TimeoutError')
    except Exception:
        pass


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
    WITHDRAW_MESSAGE = 'withdraw_message'
    CHANNEL_SCOPE_CHANGED = 'channel_scope_changed'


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
    # a signal holds labels and IDs only, so a channel's narrowing deletes nothing: D-6's curator checks the
    # channel's audience when it reads source text
    if _config is None or withdrawal.kind in (WithdrawalKind.PAUSE, WithdrawalKind.CHANNEL_SCOPE_CHANGED):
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
    emoji reaches the row, a source, a log line or a counter. Never raises, like `emit`; its id means accepted."""
    failure = None
    try:
        polarity = EMOJI.get(emoji.replace('\ufe0f', '')) if type(emoji) is str else None
        if (polarity is None or not _source_ok(message_ref) or message_ref.kind != 'message'
                or channel_readable_by_everyone is not True or reactor_is_bot is not False
                or reactor_is_fri is not False or reactor_memory_on is not True):
            return None
        return await emit(Kind.REACTION, labels=Labels(), polarity=polarity, subject=None, scope=Scope.PUBLIC,
                          sources=frozenset({message_ref}))
    except Exception as exc:
        failure = f'signal not stored: {type(exc).__name__}'
    _warn(failure)
    return None
