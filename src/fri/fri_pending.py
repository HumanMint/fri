"""Pure protocol v1 clarification gates; controller owns persistence."""

import time

from .fri_context import ChatSource
from .gene_controls import arguments, requested
from .state.fri_pending import TTL, answer_text, cancelled
from .state.fri_pending import Clarification as Clarification
from .state.fri_pending import research_query as research_query


def completion(pending, text, action, argument, source, guild, conversation, user, revision, bot_id=''):
    """Pure shared gate; runtime also refetches both real public Discord messages."""
    if not pending or action not in ('play', 'volume') or pending.get('goal') != action or cancelled(text):
        return False
    try:
        origin = ChatSource.model_validate(pending['source']).check(guild, conversation, user)
        current = ChatSource.model_validate(source).check(guild, conversation, user)
        return (origin.kind == current.kind == 'discord_message' and origin.guild_id == current.guild_id
                and 0 < int(current.id)-int(origin.id) and pending['revision'] == revision
                and -5 <= time.time()-origin.timestamp().timestamp() <= TTL
                and -5 <= time.time()-current.timestamp().timestamp() <= TTL
                and requested(pending['request_text'], action)
                and ' '.join(argument.split()).casefold() == answer_text(text, bot_id).casefold()
                and bool(arguments(action, argument)))
    except (ValueError, KeyError, TypeError):
        return False
