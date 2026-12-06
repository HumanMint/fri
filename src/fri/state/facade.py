"""The state facade (I-2): the only way the agent reaches stored state. Namespaces, and the methods that
exist so far: `chat.context_evidence`. The rest arrive with the controller lift, one per Fri-facing route."""

from __future__ import annotations

import asyncio
import logging
from typing import Callable

from fastapi import HTTPException
from fastapi.encoders import jsonable_encoder
from pydantic import ValidationError

from ..kernel.audience import Audience
from ..kernel.fenced import fenced_store_read
from ..kernel.ids import ChannelId
from .api import ContextRequest, chat_context, check_service
from .context_evidence import ContextEvidence, rebuild_context, split_context
from .errors import ContextRefused, ContextUnavailable

LOG = logging.getLogger(__name__)


class Chat:
    """Context, pending, turn, turn check, withdrawals, channels, message sources, research, operations."""

    def __init__(self, controller=None) -> None:
        self._controller = controller  # `.app` and `.settings`: the embedded controller (fri.state.embed)

    async def _read(self, body: ContextRequest) -> dict:
        """`/chat/context` for `body`, on a worker thread: the route's own checks (`api.chat_context`), then the pure read,
        called directly, with no route, no socket and no bearer."""
        if self._controller is None:
            raise ContextUnavailable('no controller')
        controller = self._controller
        try:
            # What the route does before its handler: the Fri service gate (`auth('fri')`), then the request's validation
            # from its fields (a copied model isn't validated again by being copied).
            check_service(controller.settings, 'fri')
            try:
                body = ContextRequest.model_validate(body.model_dump())
            except ValidationError as invalid:
                raise ContextRefused('; '.join(f"{'.'.join(map(str, e['loc']))}: {e['msg']}" for e in invalid.errors()),
                                     422) from None
            read = await asyncio.to_thread(chat_context, controller.settings, controller.app.state.store, body)
            return jsonable_encoder(read.response)  # what the route would have sent, and no more
        except ContextRefused:
            raise
        except HTTPException as refusal:
            raise ContextRefused(str(refusal.detail), refusal.status_code) from None
        except Exception as fault:
            # nothing else logs a fault here (the route's server does when serving): its kind, never its message
            LOG.warning('the context read failed: %s', type(fault).__name__)
            raise ContextUnavailable('the context read failed') from None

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

        response, readables = await fenced_store_read(lambda: self._read(body), describe)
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
