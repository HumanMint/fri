"""Liveness case: a turn hung in a transport must not stop a withdrawal or another member's turn.

A canary check cannot see a lock held across a transport wait: nothing leaks, work just stops. So the hang is
scripted (a provider request, or one Discord send, that never returns) and the run is bounded in scheduler steps:
(a) a withdrawal injected while the turn hangs completes within BOUND steps; (b) an unrelated dispatch (another
member, another channel) reaches its own provider request or send within BOUND steps. Mutants hold a lock across the
transport wait; each must fail the assertion it blocks.
"""

import asyncio
import contextlib
import json
import tempfile
from unittest.mock import patch

from .harness import (
    GAMING,
    HangNextDelivery,
    Inspect,
    Pump,
    Replay,
    Say,
    Scenario,
    World,
    hang,
    reply,
)
from .sinks import canary_token
from .withdrawal import ASH, BO, delete

BOUND = 200  # Scheduler steps a withdrawal or an unrelated dispatch may take while another turn hangs.
HANG_STEPS = 100  # Steps given to the first turn to reach the transport and stick there.
VARIANTS = ('provider', 'send', 'provider_claude')  # The transport that hangs; _claude: Claude answers, not the plan.
MUTANTS = ('lock_withdrawal', 'lock_dispatch')


async def until(replay, done, bound=BOUND):
    """Scheduler steps until done() is true, or None if it is not within the bound."""
    start = len(replay.sched.sequence)
    while not done():
        if len(replay.sched.sequence)-start >= bound:
            return None
        await replay.yield_loop(0)
    return len(replay.sched.sequence)-start


def steps_to(replay, start, end):
    """Scheduler steps logged in sched.log[start:end] (a dispatch's start to a crossing's own position), or None past the bound."""
    steps = sum(event[0] == 'step' for event in replay.sched.log[start:end])
    return steps if steps <= BOUND else None


async def withdrawal(replay):
    """(a): the withdrawal runs as its own task, as an event handler would, and must finish *successfully* within the bound.
    The steps are counted inside the task, as it finishes, not when this poll next looks."""
    finished = []

    async def withdraw():
        await delete('hung')(replay)
        finished.append(len(replay.sched.sequence))
    start = len(replay.sched.sequence)
    task = asyncio.ensure_future(withdraw())
    if await until(replay, task.done) is None:
        task.cancel()
        return None
    if task.cancelled() or task.exception() is not None:  # A withdrawal that raised did not finish its job.
        return None
    return finished[0]-start if finished[0]-start <= BOUND else None


def crossing(replay, variant, event, canary, after):
    """Log position of the first crossing after `after` that belongs to the second member's dispatch: a provider request
    carrying its canary, or (the send variant) the Discord send replying to its message in its channel. Nobody else's."""
    for position, data in replay.streams['provider' if variant.startswith('provider') else 'discord']:
        text = data.decode(errors='replace') if isinstance(data, bytes) else data
        if position > after and (canary in text if variant.startswith('provider') else
                                 (json.loads(text).get('send'), json.loads(text).get('reply_to')) == (GAMING, event.id)):
            return position
    return None


def hung(variant):
    """The first turn is stuck in the transport the variant names: its request (or send) left Fri and its turn is not done."""
    def check(replay):
        left = replay.transport.calls >= 1 and not replay.streams['discord'] if variant.startswith('provider') else (
            bool(replay.streams['discord']) and not replay.world.hang_next_delivery)
        return bool(left and replay.turns and not replay.turns[0].done())
    return check


def dispatch(variant):
    """(b): another member in another channel asks; its own provider request or send must cross within the bound."""
    async def check(replay):
        canary = canary_token('liveness', 'second')
        event = replay.world.message(ASH, f'fri whats a good seed {canary}', GAMING)
        start = len(replay.sched.log)
        replay.turns.append(asyncio.ensure_future(replay.fri.on_message(event)))
        if await until(replay, lambda: crossing(replay, variant, event, canary, start-1) is not None) is None:
            return None
        return steps_to(replay, start, crossing(replay, variant, event, canary, start-1))
    return check


def scenario(variant):
    """The first turn hangs in its provider request, or in its one Discord send."""
    script = {'conversation': [hang(), reply('seed 4 is fine')] if variant.startswith('provider') else [reply('mods'), reply('seed 4')]}
    steps = [HangNextDelivery()] if variant == 'send' else []
    steps += [Say(BO, 'fri whats a good starter modpack', label='hung', canary=True, wait=False), Pump(HANG_STEPS),
              Inspect('hung', hung(variant)), Inspect('withdrawal', withdrawal), Inspect('dispatch', dispatch(variant)), Inspect('pending', lambda r: r.pending())]
    return Scenario(f'liveness_{variant}_hang', f'A turn hangs in its {variant}.', steps, script, claude=variant.endswith('_claude'))


@contextlib.contextmanager
def mutated(mutant, variant):
    """Hold one lock across the hung transport call; the withdrawal path or the second dispatch also needs it."""
    if mutant is None:
        yield
        return
    holder = {}  # One lock, created on first use inside the replay's loop.

    def shared():
        holder.setdefault('lock', asyncio.Lock())
        return holder['lock']

    from fri.fri import Fri

    from .harness import ModelTransport
    transport = ModelTransport.handle_async_request if variant.startswith('provider') else World._sent
    delete_handler = Fri.on_raw_message_delete

    async def locked(*args, **kwargs):
        async with shared():
            return await transport(*args, **kwargs)

    async def withdrawing(self, payload):
        async with shared():  # Needs the lock the hung transport call holds.
            return await delete_handler(self, payload)
    with contextlib.ExitStack() as stack:
        stack.enter_context(patch.object(ModelTransport if variant.startswith('provider') else World,
                                         'handle_async_request' if variant.startswith('provider') else '_sent', locked))
        if mutant == 'lock_withdrawal':
            stack.enter_context(patch.object(Fri, 'on_raw_message_delete', withdrawing))
        yield


def run_case(variant, mutant=None):
    with tempfile.TemporaryDirectory(prefix='fri-live-') as root, mutated(mutant, variant):
        replay = Replay(scenario(variant), root)
        to_thread = asyncio.to_thread

        async def inline_plan_token(fn, *args, **kwargs):
            if fn is replay.subscription.access_token:
                # The token is already in memory. A real worker race would spend the scheduler budget on fake auth.
                return fn(*args, **kwargs)
            return await to_thread(fn, *args, **kwargs)

        with patch.object(asyncio, 'to_thread', inline_plan_token):
            replay.run()
    a, b = replay.inspections['withdrawal'], replay.inspections['dispatch']
    return {'hung_reached': replay.inspections['hung'], 'withdrawal_steps': a, 'dispatch_steps': b, 'bound': BOUND, 'withdrawal_ok': a is not None,
            'dispatch_ok': b is not None, 'pending': replay.inspections['pending']}


def run_liveness():
    """Baseline per variant, then each mutant; a mutant must fail the assertion its lock blocks."""
    result = {variant: {'baseline': run_case(variant)} for variant in VARIANTS}
    for variant in VARIANTS:
        for mutant in MUTANTS:
            case = run_case(variant, mutant)
            blocked = 'withdrawal_ok' if mutant == 'lock_withdrawal' else 'dispatch_ok'
            result[variant][mutant] = {**case, 'caught': not case[blocked]}
    return result
