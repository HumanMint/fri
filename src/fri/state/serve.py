"""Run the lifted controller's ASGI app inside the Fri process, on Fri's own event loop."""
import asyncio
import contextlib
import re
import socket

import uvicorn


class EmbeddedServer(uvicorn.Server):
    @contextlib.contextmanager
    def capture_signals(self):
        # uvicorn's own would replace Fri's SIGINT/SIGTERM handlers (fri.main) and re-raise on exit.
        yield


async def _finished(task):
    """Wait for the server task; a further cancellation can't cut it short."""
    interrupted = None
    while not task.done():
        try:
            await asyncio.wait([task])
        except asyncio.CancelledError as cancelled:
            interrupted = cancelled
    if not task.cancelled():
        task.exception()  # Marked retrieved: the failure is the caller's to see, not a logged warning.
    if interrupted:
        raise interrupted


async def start(app, host='127.0.0.1', port=0):
    """Serve `app` and return (server, task, port) once it accepts connections."""
    # Bound here, not by uvicorn: its own bind failure is sys.exit(3), which asyncio would let kill the process.
    sock = socket.socket()
    try:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind((host, port))
    except OSError:
        sock.close()
        raise
    # A graceful stop waits for open connections; a peer holding one open must not hang Fri's shutdown.
    server = EmbeddedServer(uvicorn.Config(app, lifespan='off', access_log=False, log_config=None,
                                           timeout_graceful_shutdown=5))
    task = asyncio.create_task(server.serve([sock]))
    try:
        while not server.started:
            if task.done():
                task.result()
                raise RuntimeError('embedded controller stopped before it started')
            await asyncio.sleep(0.01)
    except BaseException:  # Cancelled or failed mid-start: leave nothing bound and no task running.
        # Synchronous first: closing never waits, so another cancellation cannot skip it.
        server.should_exit = True
        for listener in getattr(server, 'servers', ()):
            listener.close()
        sock.close()
        if not server.started:  # A started server stops gracefully on should_exit; one still starting may be stuck.
            task.cancel()
        await _finished(task)
        raise
    return server, task, sock.getsockname()[1]


async def stop(server, task):
    server.should_exit = True
    await task


# What Red reaches from outside the Fri process. Default-deny: a route added later stays local-only.
RED_ROUTES = ('/health', '/status', '/privacy/erase', '/runtime/health', '/runtime/controls/poll',
              r'/runtime/controls/[^/]+/(?:start|finish)')
# And the coding worker, once it has a token.
WORKER_ROUTES = ('/worker/open', '/worker/claim', r'/worker/[a-f0-9]{12}/(?:heartbeat|usage|finish|settle)')


class Allowlist:
    """ASGI wrapper: only the listed paths reach `app`; everything else is a 404 with no body detail."""

    def __init__(self, app, patterns=RED_ROUTES):
        self.app, self.allowed = app, [re.compile(p) for p in patterns]

    async def __call__(self, scope, receive, send):
        if scope['type'] == 'http' and not any(p.fullmatch(scope['path']) for p in self.allowed):
            await send({'type': 'http.response.start', 'status': 404, 'headers': [(b'content-length', b'0')]})
            await send({'type': 'http.response.body', 'body': b''})
            return
        if scope['type'] == 'websocket':
            await receive()
            await send({'type': 'websocket.close'})  # The controller serves none.
            return
        await self.app(scope, receive, send)
