"""The policy decision (I-1): who may cause what, where. Model output is a payload, never the actor."""

from __future__ import annotations

import uuid
from typing import Any, Mapping

from .audience import Audience
from .evidence import Authorized, ReadSet

# Actions that need the member's explicit confirmation; filled in as actions are added.
NEEDS_CONFIRMATION: frozenset[str] = frozenset()


class NotAuthorized(Exception):
    pass


def authorize(
    actor: str,
    action: str,
    audience: Audience,
    payload: Mapping[str, Any],
    read_set: ReadSet,
    *,
    offered: frozenset[str],
    confirmed: bool,
) -> Authorized:
    """Refuse an action not offered this turn, or one that needs confirmation and lacks it."""
    if action not in offered:
        raise NotAuthorized(f"{action} was not offered this turn")
    if action in NEEDS_CONFIRMATION and not confirmed:
        raise NotAuthorized(f"{action} needs confirmation")
    return Authorized(actor, action, audience, payload, read_set, uuid.uuid4().hex)
