"""The state facade (I-2): the only way the agent reaches stored state. Namespaces, and the methods that
exist so far: `chat.context_evidence`. The rest arrive with the controller lift, one per Fri-facing route."""

from __future__ import annotations

import httpx

from ..kernel.audience import Audience
from ..kernel.fenced import fenced_store_read
from .api import ContextRequest
from .context_evidence import ContextEvidence, assemble, parts
from .errors import UNREACHABLE, ControllerRejected, ControllerUnavailable
from .fri_protocol import PROTOCOL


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
            raise ControllerUnavailable(UNREACHABLE)
        headers = {"Authorization": "Bearer " + self._controller.settings.fri_token, "X-Fri-Contract": PROTOCOL}
        try:
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=self._controller.app), base_url="http://controller"
            ) as client:
                response = await client.post(path, json=body.model_dump(mode="json"), headers=headers)
        except httpx.HTTPError:
            raise ControllerUnavailable(UNREACHABLE) from None
        if response.status_code >= 400:
            try:
                data = response.json()
            except ValueError:
                data = None
            detail = str(data.get("detail", "Controller rejected this request")) if isinstance(data, dict) else (
                "Controller rejected this request")
            if response.status_code < 500:
                raise ControllerRejected(detail, response.status_code)
            raise ControllerUnavailable(UNREACHABLE)
        return response.json()

    async def context_evidence(self, body: ContextRequest, audience: Audience) -> ContextEvidence:
        """`/chat/context` for `body`, as evidence. `audience` is the selected conversation's (E-4a's
        `audience_of`), which parts without an audience of their own take."""
        response, readables = await fenced_store_read(
            lambda: self._route("/chat/context", body), lambda r: [p[1:] for p in parts(r, body, audience)]
        )
        return assemble(response, [p[0] for p in parts(response, body, audience)], readables)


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
