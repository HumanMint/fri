import asyncio
import json
import time
from types import SimpleNamespace

from fri import fri as runtime
from fri.loop_lag import LoopLag


def test_a_blocked_loop_shows_as_lag_and_the_window_forgets_it():
    async def go():
        lag = LoopLag(tick=0.02, window=0.3)
        lag.start()
        await asyncio.sleep(0.1)
        quiet = lag.status()
        time.sleep(0.25)  # Block the loop the way a CPU-heavy handler would.
        await asyncio.sleep(0.05)
        blocked = lag.status()
        await asyncio.sleep(0.5)
        forgotten = lag.status()
        lag.stop()
        return quiet, blocked, forgotten
    quiet, blocked, forgotten = asyncio.run(go())
    assert quiet['max_window_ms'] < 100 and blocked['max_window_ms'] >= 200 and forgotten['max_window_ms'] < 100


def test_nothing_is_reported_before_the_first_tick():
    assert LoopLag().status() == {'last_ms': None, 'max_window_ms': None}


def test_loop_lag_is_in_the_health_file(tmp_path):
    async def go():
        lag = LoopLag(tick=0.02)
        lag.start()
        await asyncio.sleep(0.1)
        fri = SimpleNamespace(agent=None, jpcall_engine=None, lag=lag, data=tmp_path, guild_id=1, chat=SimpleNamespace(latched=lambda: None),
                              get_guild=lambda guild: None, get_channel=lambda channel: None, is_ready=lambda: False,
                              _connection=SimpleNamespace(_status='online'))
        await runtime.Fri.health.coro(fri)
        lag.stop()
    asyncio.run(go())
    written = json.loads((tmp_path / 'fri-health.json').read_text())['loop_lag']
    assert set(written) == {'last_ms', 'max_window_ms'} and written['max_window_ms'] is not None
