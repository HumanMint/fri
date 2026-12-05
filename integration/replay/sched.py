"""Scheduler-step and checkpoint counting, with an injector that fires at an exact position.

A step is one resumption (send or throw) of any `async def` task on the replay's loop. A checkpoint is one fake I/O
boundary. Loop callbacks that are not task resumptions (timers, future callbacks) are not steps.

Every step, checkpoint, sink write and the injection itself is appended to one ordered list, `Scheduler.log`. A sink
item's position is its index there, and "after the withdrawal" means after the injection's own index.
"""

import asyncio
import collections.abc
import itertools
import types
import weakref


class Injector:
    """Run action(replay) immediately before scheduler step k resumes, or before checkpoint k proceeds.

    at is ('step', k) or ('checkpoint', k), counting from 0 over the run's own sequence. The action may be
    sync or async; an async one is driven inline and must not wait on anything that is not already done.
    """

    def __init__(self, at, action):
        family, k = at
        if family not in ('step', 'checkpoint') or not isinstance(k, int) or isinstance(k, bool) or k < 0:
            raise ValueError(f'bad injection point {at!r}')
        self.at, self.action, self.fired = (family, k), action, 0


def drive(result):
    """Run an action's awaitable to completion without the event loop."""
    if not hasattr(result, '__await__'):
        return
    iterator = result.__await__()
    while True:
        try:
            waiting = iterator.send(None)
        except StopIteration:
            return
        if waiting is not None and not waiting.done():
            raise RuntimeError('an injected action awaited something pending; fakes and the sync controller never need that')


class _Counted(collections.abc.Coroutine):
    """A thin proxy that counts every resumption of the wrapped coroutine."""

    def __init__(self, coro, sched):
        self._coro, self._sched = coro, sched
        self.__qualname__ = getattr(coro, '__qualname__', type(coro).__name__)
        if sched.paused and not sched.stopped:  # Created by an injected action: the withdrawal's own queued work.
            self.__qualname__ = 'injected:' + self.__qualname__
        # Async-generator finalizers (aclose) run whenever the interpreter drops the generator: not repeatable.
        self._counted = isinstance(coro, types.CoroutineType)

    def send(self, value):
        if self._counted:
            self._sched.step(self.__qualname__, 'send')
        return self._coro.send(value)

    def throw(self, *args):
        if self._counted:
            self._sched.step(self.__qualname__, 'throw')
        return self._coro.throw(*args)

    def close(self):
        return self._coro.close()

    def __await__(self):
        return self._coro.__await__()


class Scheduler:
    def __init__(self, replay, injector=None):
        self.replay, self.injector, self.error = replay, injector, None
        self.sequence = []  # (coroutine name, 'send' | 'throw') per step: deterministic, unlike task names
        self.kinds = []  # checkpoint kind per checkpoint
        self.created = weakref.WeakKeyDictionary()  # task -> creation number, for a stable cancel order
        self._numbers = itertools.count()  # Not len(created): finished tasks leave it, and numbers would repeat.
        self.agens = weakref.WeakKeyDictionary()  # async generator -> first-iteration number
        self.uncounted = set()  # coroutine names whose steps are harness bookkeeping (the teardown's settle ticks)
        self.paused = False  # True inside an injected action and after the run: no step or checkpoint is counted
        self.stopped = False  # After the run: nothing is recorded either
        self.log = []  # ('step', name, kind) | ('checkpoint', kind) | ('sink', sink) | ('injection', family, k)
        self.injected_at = None  # The injection's own index in log

    async def close_asyncgens(self, limit):
        """Close live async generators, started in first-iteration order (the loop's own shutdown uses a weak set's
        order) and awaited together, since one generator's cleanup can wait on another's. Cleanup still running
        after `limit` seconds fails the run."""
        agens = [agen for agen, _ in sorted(self.agens.items(), key=lambda item: item[1])]  # items(): a snapshot
        closing = asyncio.gather(*(agen.aclose() for agen in agens), return_exceptions=True)  # Like the loop's own
        try:  # shutdown, a failing finalizer doesn't stop the others.
            await asyncio.wait_for(closing, limit)
        except TimeoutError:
            self.error = self.error or RuntimeError('async generator cleanup did not finish at teardown')
        await asyncio.get_running_loop().shutdown_asyncgens()

    def install(self, loop):
        first = loop._asyncgen_firstiter_hook  # Called on each generator's first iteration while the loop runs.

        def firstiter(agen):
            self.agens[agen] = next(self._numbers)
            first(agen)
        loop._asyncgen_firstiter_hook = firstiter
        def factory(loop, coro, **kwargs):
            task = asyncio.Task(_Counted(coro, self), loop=loop, **kwargs)
            self.created[task] = next(self._numbers)
            return task
        loop.set_task_factory(factory)

    @property
    def events(self):
        return len(self.log)

    def stop(self):
        self.paused = self.stopped = True

    def untracked(self):
        """Fail the run when the current task bypassed the counting factory (asyncio.Task(...)): its steps aren't
        counted, so its writes' positions wouldn't repeat. Checked at each sink write and checkpoint, so a task that
        finishes before teardown is caught too."""
        try:
            task = asyncio.current_task()
        except RuntimeError:  # No running loop: a worker thread.
            return
        if task is not None and task not in self.created:
            self.error = self.error or RuntimeError('a task created without the loop\'s task factory reached a sink')

    def sink(self, sink):
        """Log a sink write and return its position, or None after the run."""
        if self.stopped:
            return None
        self.untracked()
        self.log.append(('sink', sink))
        return len(self.log) - 1

    def reraise(self):
        if self.error:
            raise self.error
        if self.injector and not self.injector.fired:
            raise RuntimeError(f'injection point {self.injector.at!r} was never reached')

    def step(self, name, kind):
        if not self.paused and name not in self.uncounted:
            self._count('step', self.sequence, (name, kind))

    def checkpoint(self, kind):
        """True when counted (not an injected action's own I/O)."""
        if self.paused:
            return False
        self.untracked()
        self._count('checkpoint', self.kinds, kind)
        return True

    def _count(self, family, log, entry):
        injector = self.injector
        if injector and not injector.fired and injector.at == (family, len(log)):
            injector.fired += 1
            self.injected_at = len(self.log)
            self.log.append(('injection', family, len(log)))
            self.paused = True
            try:
                drive(injector.action(self.replay))
            except BaseException as exc:  # A task may swallow it; run() re-raises it.
                self.error = exc
                raise
            finally:
                self.paused = False
        log.append(entry)
        self.log.append((family, *entry) if family == 'step' else (family, entry))
