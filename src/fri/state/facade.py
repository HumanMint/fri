"""The state facade (I-2): the only way the agent reaches stored state. Namespaces, and the methods that
exist so far: `chat.context_evidence`. The rest arrive with the controller lift, one per Fri-facing route."""

from __future__ import annotations

import logging
from typing import Callable

import httpx

from ..kernel.audience import Audience
from ..kernel.fenced import fenced_store_read
from ..kernel.ids import ChannelId
from .api import ContextRequest
from .context_evidence import ContextEvidence, rebuild_context, split_context
from .errors import ContextRefused, ContextUnavailable
from .fri_protocol import PROTOCOL

LOG = logging.getLogger(__name__)


class Chat:
    """Context, pending, turn, turn check, withdrawals, channels, message sources, research, operations."""

    def __init__(self, controller=None) -> None:
        self._controller = controller  # `.app` and `.settings`: the embedded controller (fri.state.embed)

    async def _route(self, path: str, body) -> dict:
        """POST `body` to the controller's own app in process: no socket, the `fri` bearer, and every check
        the route makes (`actor()`, `chat_scope()`, the mention branch, the pruning)."""
        # shortcut: the facade calls the /chat/context route in process; when A-3b moves the handler bodies out of
        # create_app, it calls the body directly and the httpx transport import leaves fri.state
        if self._controller is None:
            raise ContextUnavailable('no controller')
        headers = {"Authorization": "Bearer " + self._controller.settings.fri_token, "X-Fri-Contract": PROTOCOL}
        try:
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=self._controller.app, raise_app_exceptions=False),
                base_url="http://controller",
            ) as client:
                response = await client.post(path, json=body.model_dump(mode="json"), headers=headers)
        except httpx.HTTPError:
            raise ContextUnavailable('the route call failed') from None
        if response.status_code >= 400:
            try:
                data = response.json()
            except ValueError:
                data = None
            detail = str(data.get("detail", "Controller rejected this request")) if isinstance(data, dict) else (
                "Controller rejected this request")
            if response.status_code < 500:
                raise ContextRefused(detail, response.status_code)
            # in process nothing else logs an unhandled fault (uvicorn does when serving): the status, never its message
            LOG.warning("controller %s answered %s", path, response.status_code)
            raise ContextUnavailable(f'the route answered {response.status_code}')
        return response.json()

    async def context_evidence(
        self, body: ContextRequest, audience: Audience, audience_of: Callable[[ChannelId], Audience | None]
    ) -> ContextEvidence:
        """`/chat/context` for `body`, as evidence. `audience` is the selected conversation's, which parts without
        an audience of their own take. `audience_of` is E-4a's: synchronous, from what is already known, never
        fetching, `None` for a channel it can't resolve. It is called on the loop while the rows are wrapped, for
        every label derived from a channel's visibility (a profile note's origin, an `elsewhere` row)."""

        body = body.model_copy(deep=True)  # one snapshot, for the route and for the wrapping
        slots = []

        def describe(response):
            split = split_context(response, body, audience, audience_of)
            slots[:] = [p[0] for p in split]  # the last attempt's, which is the one that is wrapped
            return [p[1:] for p in split]

        response, readables = await fenced_store_read(lambda: self._route("/chat/context", body), describe)
        return rebuild_context(response, slots, readables)


class Memory:
    """Notes, note edits, summary, control."""


class Agent:
    """State, settings, admit, context, authors, learning, reports, usage."""


class Requests:
    """Requests, reviews, requester notices, pause, rollback."""


class Usage:
    pass


class Models:
    pass


class Controls:
    """The Fri side of Gene controls."""


class Social:
    """Reminders, plans."""


class Workspace:
    """Work, posts, outbox."""


class Repairs:
    pass


class State:
    """One object, one namespace per domain; see I-2 in the agent-core interfaces."""

    def __init__(self, controller=None) -> None:
        self.chat = Chat(controller)
        self.memory = Memory()
        self.agent = Agent()
        self.requests = Requests()
        self.usage = Usage()
        self.models = Models()
        self.controls = Controls()
        self.social = Social()
        self.workspace = Workspace()
        self.repairs = Repairs()
