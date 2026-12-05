"""Scheduler-step and checkpoint counting, with an injector that fires at an exact position.

A step is one resumption (send or throw) of any `async def` task on the replay's loop. A checkpoint is one fake I/O
boundary. Loop callbacks that are not task resumptions (timers, future callbacks) are not steps.
"""

import asyncio
import collections.abc
import types


class Injector:
    """Run action(replay) immediately before scheduler step k resumes, or before checkpoint k proceeds.

    at is ('step', k) or ('checkpoint', k), counting from 0 over the run's own sequence. The action may be
    sync or async; an async one is driven inline and must not wait on anything that is not already done.
    """

    def __init__(self, at, action):
        family, k = at
        if family not in ('step', 'checkpoint') or not isinstance(k, int) or k < 0:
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
        self.step_checkpoints = []  # checkpoints crossed when each step resumed
        self.paused = False  # True inside an injected action and after the run: nothing is counted

    def install(self, loop):
        loop.set_task_factory(lambda loop, coro, **kwargs: asyncio.Task(_Counted(coro, self), loop=loop, **kwargs))

    def stop(self):
        self.paused = True

    def reraise(self):
        if self.error:
            raise self.error

    def step(self, name, kind):
        if not self.paused:
            self.step_checkpoints.append(len(self.kinds))
            self._count('step', self.sequence, (name, kind))

    def checkpoint(self, kind):
        """True when counted (not an injected action's own I/O)."""
        if self.paused:
            return False
        self._count('checkpoint', self.kinds, kind)
        return True

    def _count(self, family, log, entry):
        injector = self.injector
        if injector and not injector.fired and injector.at == (family, len(log)):
            injector.fired += 1
            self.paused = True
            try:
                drive(injector.action(self.replay))
            except BaseException as exc:  # A task may swallow it; run() re-raises it.
                self.error = exc
                raise
            finally:
                self.paused = False
        log.append(entry)
