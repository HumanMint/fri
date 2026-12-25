import asyncio
import contextlib
import threading

from fastapi import HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field
from starlette.concurrency import run_in_threadpool

from .control_store import Controls
from .fri_context import ChatSource
from .fri_conversation import SourceText
from .gene_controls import COMMANDS


class Scope(BaseModel):
    model_config = ConfigDict(extra='forbid')
    guild_id: str
    user_id: str
    channel_id: str
    conversation_id: str = Field(pattern=r'^(private|public):[0-9]{1,25}$')


class Control(Scope):
    source: ChatSource
    request_text: str = Field(min_length=1, max_length=4000)
    target_channel_id: str
    action: str
    argument: str = Field(max_length=240)
    revision: int = Field(ge=0)
    continuation_id: str = Field(default='', pattern=r'^(?:[0-9]{1,25})?$')
    addressed_bot_id: str = Field(default='', pattern=r'^(?:[0-9]{1,25})?$')
    burst_origin: SourceText | None = None
    turn: str = Field(default='', pattern=r'^(?:[0-9a-f]{32})?$')  # Fri's turn that asked.
    grounded: bool = False  # The companion kept the argument to the member's own words.


class Poll(BaseModel):
    actions: list[str] = Field(max_length=len(COMMANDS))


class Lease(BaseModel):
    lease: str = Field(pattern=r'^[a-f0-9]{32}$')


class Result(Lease):
    output: str = Field(default='', max_length=3000)
    blocked: str = Field(default='', max_length=300)
    uncertain: str = Field(default='', max_length=300)


class Heartbeat(BaseModel):
    model_config = ConfigDict(extra='forbid')
    guild_id: str
    sha: str = Field(pattern=r'^[a-f0-9]{40}$')
    started: float = Field(ge=0, allow_inf_nan=False)
    guild_connected: bool
    controls_running: bool


class ControlSignals:
    """Wakes what waits on the controls (Red's poll, Fri's command): handlers run in threads, so through the waiter's loop."""

    def __init__(self):
        self.lock, self.closing, self.started, self.waiters = threading.Lock(), False, 0.0, {}

    def notify(self, key=None):  # No key: everyone.
        with self.lock:
            woken = [w for k, ws in self.waiters.items() if key in (None, k) for w in ws]
        for loop, event in woken:
            with contextlib.suppress(RuntimeError):  # Its loop has closed.
                loop.call_soon_threadsafe(event.set)

    @contextlib.contextmanager
    def watch(self, key):
        waiter = (asyncio.get_running_loop(), asyncio.Event())  # Registered before the caller looks: no wake is lost.
        with self.lock:
            self.waiters.setdefault(key, []).append(waiter)
        try:
            yield waiter[1]
        finally:
            with self.lock:
                self.waiters[key].remove(waiter)
                if not self.waiters[key]:
                    del self.waiters[key]

    def close(self):
        self.closing = True
        self.notify()


def check_controls_scope(settings, body):
    if (body.guild_id != settings.guild_id or body.guild_id != (settings.runtime_guild_id or settings.guild_id)
            or not settings.chat_channel_allowed(body.guild_id, body.channel_id)):
        raise HTTPException(403, 'Gene controls and repair reports are available only in its configured server or member DMs')


def read_recent_controls(controls, body):
    return controls.recent_state(body.user_id, body.guild_id, body.conversation_id)


def register(app, store, settings, auth, poll_wait=0.0):
    controls, signals = Controls(store), ControlSignals()
    app.state.control_signals = signals

    def scope(body):
        check_controls_scope(settings, body)

    @app.get('/controls/catalog', dependencies=[auth('fri')])
    def catalog():
        return {'actions': controls.catalog(), 'dm_channel_id': settings.command_channel_id}

    @app.post('/controls/health', dependencies=[auth('fri')])
    def health(body: Scope):
        scope(body)
        return controls.health()

    @app.post('/runtime/health', dependencies=[auth('runtime')])
    def heartbeat(body: Heartbeat):
        if body.guild_id != (settings.runtime_guild_id or settings.guild_id):
            raise HTTPException(403, 'Wrong runtime server')
        controls.heartbeat(body.model_dump())
        with signals.lock:
            restarted, signals.started = body.started > signals.started, max(body.started, signals.started)
        if restarted:  # Gene restarted: what waits on a result may now be answered.
            signals.notify()
        return {'ok': True}

    @app.post('/controls/recent', dependencies=[auth('fri')])
    def recent(body: Scope):
        scope(body)
        # `correctable`: a play of theirs a correction could put right, which the three receipts may not show.
        return read_recent_controls(controls, body)

    @app.post('/controls', dependencies=[auth('fri')])
    def enqueue(body: Control):
        scope(body)
        if body.source.guild_id is not None:
            if (body.source.channel_id != body.target_channel_id or
                    body.conversation_id != 'public:'+body.target_channel_id):
                raise HTTPException(403, 'Public controls stay in their source channel')
            # channel_id is the approved parent for a public thread. Gene independently
            # verifies the actual Discord parent before starting; never redirect to it.
        elif (body.target_channel_id != settings.command_channel_id or
              not settings.chat_channel_allowed(body.guild_id, body.target_channel_id)):
            raise HTTPException(403, 'DM commands require the configured bot commands channel')
        if body.action not in controls.catalog():
            raise ValueError('Gene is not currently offering that command')
        queued = controls.enqueue(body.model_dump())
        signals.notify('queued')
        return queued

    @app.post('/controls/{identifier}/result', dependencies=[auth('fri')])
    def result(identifier: str, body: Scope):
        scope(body)
        return controls.result(identifier, body.user_id, body.guild_id, body.conversation_id)

    @app.post('/runtime/controls/poll', dependencies=[auth('runtime')])
    async def poll(body: Poll, request: Request):
        if await request.is_disconnected():
            return None
        with signals.watch('queued') as woke:
            found = await run_in_threadpool(controls.poll, body.actions)
            if found is None and poll_wait and not signals.closing:  # Long poll: Red hears of work as it is queued.
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(woke.wait(), poll_wait)
                if woke.is_set() and not signals.closing and not await request.is_disconnected():  # Never claim into a dead socket.
                    found = await run_in_threadpool(controls.poll, body.actions)
        return found

    @app.post('/runtime/controls/{identifier}/start', dependencies=[auth('runtime')])
    def start(identifier: str, body: Lease):
        controls.start(identifier, body.lease)
        return {'ok': True}

    @app.post('/runtime/controls/{identifier}/finish', dependencies=[auth('runtime')])
    def finish(identifier: str, body: Result):
        controls.finish(identifier, body.lease, body.model_dump(exclude={'lease'}))
        signals.notify(identifier)
        return {'ok': True}
