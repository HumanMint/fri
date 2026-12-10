"""The tools B and the shared kinds own, registered once. Their bodies still run through Actions.execute."""

import discord

from ...fri_history_search import FIELDS as HISTORY_FIELDS  # noqa: F401
from ...fri_history_search import valid_action
from .text import (
    CLARIFY,
    HISTORY_SEARCH_DM,
    LEARNING_OVERVIEW,
    PREVIEW_VOICE,
    RUN_LEARNING,
    WEB_SEARCH_AGAIN,
    WEB_SEARCH_HEAD,
    WEB_SEARCH_OUTSIDE,
    WEB_SEARCH_TAIL,
    WEB_SOURCES,
    WEB_SOURCES_OUTSIDE,
)
from .text import (
    HISTORY_SEARCH as HISTORY_SEARCH,
)
from .text import (
    WEB_REFINE as WEB_REFINE,
)
from .text import (
    WEB_SEARCH as WEB_SEARCH,
)

STRING = {'type': 'string'}


async def history_search(actions, offering):
    history = actions.history
    if history.dm_candidate() and not history.pages and await history.dm_offer():
        if not offering.channels:
            return {'channels': [], 'default_channel_id': '', 'remaining_searches': 1, 'max_age_days': 30,
                    'description': 'Search this DM for text. Leave channel_id, author, has and cursor blank.'}
        return {**history.descriptor(offering.channels), 'description': HISTORY_SEARCH + HISTORY_SEARCH_DM}
    if isinstance(actions.event, discord.Message) and (
        str(actions.channel) in offering.channels if actions.public else bool(offering.channels)
    ):
        return history.descriptor(offering.channels)


async def web_search(actions, offering):
    if not actions.agent.state.get('web_search_enabled'):
        return None
    if actions.invitation and actions.invitation.outside:
        return {'description': WEB_SEARCH_OUTSIDE}
    return {'description': WEB_SEARCH_HEAD + (WEB_SEARCH_AGAIN if actions.looks_again() else '. ') + WEB_SEARCH_TAIL}


async def web_sources(actions, offering):
    if actions.web_research:
        return {'description': WEB_SOURCES_OUTSIDE if actions.invitation and actions.invitation.outside else WEB_SOURCES}


async def web_refine(actions, offering):
    return None  # Only after a lookup, through the runner (offer_after).


async def preview_voice(actions, offering):
    if actions.owner:
        actions.settings_version = actions.agent.state['version']
        return {'description': PREVIEW_VOICE, 'current_voice_notes': actions.agent.config['voice_notes'],
                'max_characters': 1500}


async def learning_overview(actions, offering):
    return {'description': LEARNING_OVERVIEW} if actions.owner else None


async def run_learning(actions, offering):
    return {'description': RUN_LEARNING} if actions.owner else None


async def clarify(actions, offering):
    if not isinstance(actions.event, discord.Message):
        return None
    commands = offering.offered.get('gene_command', {}).get('commands', {})
    goals = [k for k in ('play', 'volume') if k in commands]
    if 'web_search' in offering.offered and not actions.pending:
        goals.append('web')
    return {'goals': goals, 'description': CLARIFY} if goals else None


def valid_history(args, context):
    if not valid_action({'kind': 'history_search', **args}):
        raise ValueError('Invalid history search')


def valid_clarify(args, context):
    from ...fri_pending import Clarification
    Clarification.model_validate(args)
    if args['goal'] not in context.get('actions', {}).get('clarify', {}).get('goals', []):
        raise ValueError('Unavailable clarification')


# External: it can write a short-lived research permit (POST /chat/research/start) before the lookup.
