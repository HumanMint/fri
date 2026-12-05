"""Liveness case: a turn hung in a transport must not stop a withdrawal or another member's turn.

A canary check cannot see a lock held across a transport wait: nothing leaks, work just stops. So the hang is
scripted (a provider request, or one Discord send, that never returns) and the run is bounded in scheduler steps:
(a) a withdrawal injected while the turn hangs completes within BOUND steps; (b) an unrelated dispatch (another
member, another channel) reaches its own provider request or send within BOUND steps. Mutants hold a lock across the
transport wait; each must fail the assertion it blocks.
"""

import asyncio
import contextlib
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


async def withdrawal(replay):
    """(a): the withdrawal runs as its own task, as an event handler would, and must finish within the bound."""
    task = asyncio.ensure_future(delete('hung')(replay))
    steps = await until(replay, task.done)
    if steps is None:
        task.cancel()
    return steps


def reached(variant):
    return (lambda replay: replay.transport.calls >= 2) if variant.startswith('provider') else (
        lambda replay: len(replay.streams['discord']) >= 2)


def dispatch(variant):
    """(b): another member in another channel asks; it must reach its own provider request or send."""
    async def check(replay):
        event = replay.world.message(ASH, 'fri whats a good seed', GAMING)
        replay.turns.append(asyncio.ensure_future(replay.fri.on_message(event)))
        return await until(replay, lambda: reached(variant)(replay))
    return check


def scenario(variant):
    """The first turn hangs in its provider request, or in its one Discord send."""
    script = {'conversation': [hang(), reply('seed 4 is fine')] if variant.startswith('provider') else [reply('mods'), reply('seed 4')]}
    steps = [HangNextDelivery()] if variant == 'send' else []
    steps += [Say(BO, 'fri whats a good starter modpack', label='hung', canary=True, wait=False), Pump(HANG_STEPS),
              Inspect('withdrawal', withdrawal), Inspect('dispatch', dispatch(variant)), Inspect('pending', lambda r: r.pending())]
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
        replay = Replay(scenario(variant), root).run()
    a, b = replay.inspections['withdrawal'], replay.inspections['dispatch']
    return {'withdrawal_steps': a, 'dispatch_steps': b, 'bound': BOUND, 'withdrawal_ok': a is not None,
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
