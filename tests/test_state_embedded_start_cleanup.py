"""A start that fails or is cancelled leaves no port bound and no task pending (fri #458 round 2, B1)."""
import asyncio
import socket

import pytest
from test_state_embedded import environment, free_port

from fri.state import serve
from fri.state.embed import Controller


def bindable(port):
    with socket.socket() as probe:
        probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        probe.bind(('127.0.0.1', port))


def pending():
    return [t for t in asyncio.all_tasks() if t is not asyncio.current_task()]


def watch_listeners(monkeypatch, hold=None, fail=None):
    """Record each listener's port; the second listener's `create_server` can hang or raise."""
    ports, calls, real_start, real_create = [], [], serve.start, asyncio.BaseEventLoop.create_server

    async def start(*args, **kwargs):
        ports.append(await real_start(*args, **kwargs))
        return ports[-1]

    async def create_server(self, *args, **kwargs):
        calls.append(1)
        if len(calls) == 2 and fail:
            raise fail
        if len(calls) == 2 and hold:
            await hold.wait()
        return await real_create(self, *args, **kwargs)
    monkeypatch.setattr(serve, 'start', start)
    monkeypatch.setattr(asyncio.BaseEventLoop, 'create_server', create_server)
    return ports


def test_cancelling_twice_while_the_outside_listener_is_created_frees_both_ports(tmp_path, monkeypatch):
    outside = free_port()
    ports = watch_listeners(monkeypatch, hold=asyncio.Event())

    async def go():
        starting = asyncio.create_task(
            Controller.start(environment(tmp_path, FRI_CONTROLLER_LISTEN=f'127.0.0.1:{outside}')))
        while not ports:
            await asyncio.sleep(0.01)
        await asyncio.sleep(0.2)  # The outside listener is now stuck in create_server.
        starting.cancel()
        await asyncio.sleep(0)
        starting.cancel()  # Again, while the first cancellation's cleanup is running.
        with pytest.raises(asyncio.CancelledError):
            await starting
        return pending()
    left = asyncio.run(go())
    bindable(ports[0][2])
    bindable(outside)
    assert left == []


def test_a_failing_outside_listener_leaves_no_lifespan_task_behind(tmp_path, monkeypatch):
    outside = free_port()
    ports = watch_listeners(monkeypatch, fail=OSError('listener refused'))

    async def go():
        with pytest.raises(OSError, match='listener refused'):
            await Controller.start(environment(tmp_path, FRI_CONTROLLER_LISTEN=f'127.0.0.1:{outside}'))
        return pending()
    left = asyncio.run(go())
    bindable(ports[0][2])
    bindable(outside)
    assert left == []
