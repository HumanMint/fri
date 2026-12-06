"""The state facade (I-2): the only way the agent reaches stored state. Namespaces, and the methods that
exist so far: `chat.context_evidence` and `controls.recent_evidence`. The rest arrive one per Fri-facing route."""

from __future__ import annotations

import json
import logging
from typing import Callable

from fastapi import HTTPException
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from starlette.concurrency import run_in_threadpool

from ..kernel.audience import Audience
from ..kernel.epochs import Stale
from ..kernel.evidence import SourceRef
from ..kernel.fenced import fenced_store_read
from ..kernel.ids import ChannelId, ConversationId, UserId
from . import api, control_api, fri_agent_api
from .api import ContextRequest
from .context_evidence import ContextEvidence, rebuild_context, split_context
from .control_store import Controls as ControlStore
from .controls_evidence import RecentEvidence, selection
from .errors import ContextRefused, ContextUnavailable
from .history_evidence import (
    HistoryEvidence,
    check_rows,
    history_topic_key,
    materialize_topic,
    validate_bindings,
)

LOG = logging.getLogger(__name__)


class Chat:
    """Context, pending, turn, turn check, withdrawals, channels, message sources, research, operations."""

    def __init__(self, controller=None) -> None:
        self._controller = controller  # `.app` and `.settings`: the embedded controller (fri.state.embed)

    async def _read(self, body: ContextRequest) -> dict:
        """Run the shared context handler on a worker thread after the route's admission checks."""
        if self._controller is None:
            raise ContextUnavailable('no controller')
        controller = self._controller
        try:
            api.check_service(controller.settings)
            body = await api.validated_context_request(controller.app, body)
            result = await run_in_threadpool(api.read_chat_context, controller.settings, controller.app.state.store, body)
            return jsonable_encoder(result)
        except RequestValidationError as invalid:
            raise ContextRefused(jsonable_encoder(invalid.errors()), 422) from None
        except HTTPException as refusal:
            if refusal.status_code < 500:
                raise ContextRefused(refusal.detail, refusal.status_code) from None
            LOG.warning('controller /chat/context answered %s', refusal.status_code)
            raise ContextUnavailable(f'the route answered {refusal.status_code}') from None
        except (KeyError, ValueError) as refusal:
            # Use the route's registered handler, including the more specific Conflict and Held cases.
            handlers = controller.app.exception_handlers
            handler = next(handlers[kind] for kind in type(refusal).__mro__ if kind in handlers)
            response = await handler(None, refusal)
            raise ContextRefused(json.loads(response.body)['detail'], response.status_code) from None
        except Exception as fault:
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

    def __init__(self, controller=None):
        self._controller = controller

    async def history_evidence(self, body, destination, resolve, admitted, withheld, channel_holding):
        """Offline only. Callbacks are synchronous loop-owned views of real scope and held checks."""
        body = body.model_copy(deep=True)
        if self._controller is None:
            raise ContextUnavailable('no controller')
        controller = self._controller
        try:
            api.check_service(controller.settings)
            body = await api.validated_context_request(controller.app, body, '/agent/context')
            full = fri_agent_api.context_scope(controller.settings, body)
        except RequestValidationError as invalid:
            raise ContextRefused(jsonable_encoder(invalid.errors()), 422) from None
        except HTTPException as refusal:
            raise ContextRefused(refusal.detail, refusal.status_code) from None
        try:
            origin = str(ChannelId(body.channel_id))
            destination = str(ChannelId(destination))
            origin_binding, destination_binding = resolve(ChannelId(origin)), resolve(ChannelId(destination))
            if origin_binding is None or destination_binding is None:
                raise Stale(frozenset({SourceRef('channel', origin)}))
            origin_audience, destination_audience, destination_parent = origin_binding[1], destination_binding[1], destination_binding[2]
            def bindings(keys):
                validate_bindings(body.guild_id, body.user_id, origin, destination, origin_audience,
                                  destination_audience, destination_parent, resolve, admitted, withheld, channel_holding, keys)
            bindings(())
        except (TypeError, ValueError, IndexError):
            raise Stale(frozenset()) from None
        store, agent = controller.app.state.store, controller.app.state.agent

        async def read():
            def work():
                keys = []
                def capture(db, rows):
                    revision, enabled = store._privacy_state(db, body.user_id)
                    keys.extend(history_topic_key(row, body.guild_id, revision, enabled) for row in rows)
                    if any(materialize_topic(db, store, key) is None for key in keys):
                        raise Stale(frozenset({SourceRef('member', body.user_id)}))
                profile = agent.context(origin, body.user_id, body.guild_id, capture_topics=capture if full else None)
                if not full:
                    keys.clear()
                check_rows(store, keys, body.guild_id, origin, destination, body.user_id, profile['revision'], profile['enabled'])
                return profile, tuple(keys)
            try:
                return await run_in_threadpool(work)
            except Stale:
                raise
            except Exception as fault:
                LOG.warning('the history read failed: %s', type(fault).__name__)
                raise ContextUnavailable('the history read failed') from None

        def describe(result):
            profile, keys = result
            bindings(keys)
            if not full:
                return []
            return [(row, {SourceRef('member', body.user_id), SourceRef('server_memory', body.guild_id),
                           SourceRef('channel', origin), SourceRef('channel', destination),
                           SourceRef('message', key.source)}, origin_audience)
                    for row, key in zip(profile['historical_topics'], keys, strict=True)]

        (profile, keys), readables = await fenced_store_read(read, describe)
        return HistoryEvidence(readables, keys, body.guild_id, body.user_id, origin, destination,
                               origin_audience, destination_audience, destination_parent, profile['revision'], profile['enabled'])

    async def recheck_history(self, evidence, resolve, admitted, withheld, channel_holding):
        if any((key.revision, key.enabled) != (evidence.revision, evidence.enabled) for key in evidence.keys):
            raise Stale(frozenset({SourceRef('member', evidence.user)}))
        def bindings():
            validate_bindings(evidence.guild, evidence.user, evidence.origin, evidence.destination,
                              evidence.origin_audience, evidence.destination_audience, evidence.destination_parent,
                              resolve, admitted, withheld, channel_holding, evidence.keys)
        bindings()
        try:
            await run_in_threadpool(check_rows, self._controller.app.state.store, evidence.keys, evidence.guild, evidence.origin, evidence.destination,
                                    evidence.user, evidence.revision, evidence.enabled)
        except Stale:
            raise
        except Exception as fault:
            LOG.warning('the history recheck failed: %s', type(fault).__name__)
            raise ContextUnavailable('the history recheck failed') from None
        bindings()


class Requests:
    """Requests, reviews, requester notices, pause, rollback."""


class Usage:
    pass


class Models:
    pass


class Controls:
    """The Fri side of Gene controls."""

    def __init__(self, controller=None):
        self._controller = controller

    async def recent_evidence(self, body: control_api.Scope, audience: Audience, audience_of, target_allowed) -> RecentEvidence:
        """Filter durable invalidity from evidence; the legacy route retains its unfiltered 200 payload."""
        body = body.model_copy(deep=True)
        if self._controller is None:
            raise ContextUnavailable('no controller')
        controller = self._controller
        try:
            api.check_service(controller.settings)
            body = await api.validated_context_request(controller.app, body, '/controls/recent')
            control_api.check_controls_scope(controller.settings, body)
        except RequestValidationError as invalid:
            raise ContextRefused(jsonable_encoder(invalid.errors()), 422) from None
        except HTTPException as refusal:
            raise ContextRefused(refusal.detail, refusal.status_code) from None
        conversation = ConversationId(body.conversation_id)
        origin = SourceRef('channel', conversation.channel_id)
        if conversation.private:
            try:
                expected = Audience.dm(UserId(body.user_id), conversation)
            except ValueError:
                expected = Audience.nowhere()
            if audience != expected:
                raise Stale(frozenset({origin}))
        elif audience_of(conversation.channel_id) != audience:
            raise Stale(frozenset({origin}))

        async def read():
            try:
                return await run_in_threadpool(selection, ControlStore(controller.app.state.store), body, audience, target_allowed)
            except (Stale, ContextRefused, ContextUnavailable):
                raise
            except Exception as fault:
                LOG.warning('the controls read failed: %s', type(fault).__name__)
                raise ContextUnavailable('the controls read failed') from None

        def describe(result):
            if not conversation.private and audience_of(conversation.channel_id) != audience:
                raise Stale(frozenset({origin}))
            rows, eligibility = result
            base = {SourceRef('member', body.user_id), SourceRef('server_memory', body.guild_id),
                    SourceRef('conversation_memory', body.conversation_id), origin}
            parts = []
            for receipt, key in rows:
                refs = base | {SourceRef('channel', key.target)} | {SourceRef('message', i) for i in key.sources}
                parts.append((receipt, refs, audience))
            refs = set(base)
            if eligibility.play:
                refs |= {SourceRef('message', i) for i in eligibility.play.sources}
            parts.append((eligibility.selected is not None and not eligibility.consumed and not eligibility.invalid_play, refs, audience))
            return parts

        result, readables = await fenced_store_read(read, describe)
        rows, eligibility = result
        return RecentEvidence(readables[:-1], tuple(key for _, key in rows), readables[-1], eligibility)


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
        self.agent = Agent(controller)
        self.requests = Requests()
        self.usage = Usage()
        self.models = Models()
        self.controls = Controls(controller)
        self.social = Social()
        self.workspace = Workspace()
        self.repairs = Repairs()
