"""How late the event loop runs a 1 s timer: the controller and Discord now share one loop and one crash domain."""
import asyncio
import collections
import time


class LoopLag:
    def __init__(self, tick=1.0, window=60.0):
        self.tick, self.window, self.samples, self.task = tick, window, collections.deque(), None

    def start(self):
        self.task = asyncio.create_task(self.run())

    def stop(self):
        if self.task:
            self.task.cancel()

    async def run(self):
        last = time.monotonic()
        while True:
            await asyncio.sleep(self.tick)
            now = time.monotonic()
            self.samples.append((now, max(0.0, now - last - self.tick)))
            last = now

    def status(self):
        """Latest lag and the worst lag over the last `window` seconds, in milliseconds (None before the first tick)."""
        cutoff = time.monotonic() - self.window
        while self.samples and self.samples[0][0] < cutoff:
            self.samples.popleft()
        if not self.samples:
            return {'last_ms': None, 'max_window_ms': None}
        return {'last_ms': round(self.samples[-1][1] * 1000), 'max_window_ms': round(max(s[1] for s in self.samples) * 1000)}
