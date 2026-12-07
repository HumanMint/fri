"""The tools B and the shared kinds own, registered once. Their bodies still run through Actions.execute."""

import discord

from ...fri_history_search import FIELDS as HISTORY_FIELDS
from ...fri_history_search import requested as history_requested
from . import Effect, Scope, Verify
from . import register_legacy as tool
from .text import (
    CLARIFY,
    HISTORY_SEARCH,
    LEARNING_OVERVIEW,
    PREVIEW_VOICE,
    RUN_LEARNING,
    WEB_REFINE,
    WEB_SEARCH,
    WEB_SEARCH_AGAIN,
    WEB_SEARCH_HEAD,
    WEB_SEARCH_OUTSIDE,
    WEB_SEARCH_TAIL,
    WEB_SOURCES,
    WEB_SOURCES_OUTSIDE,
)

STRING = {'type': 'string'}


async def history_search(actions, offering):
    if actions.history.dm_candidate():
        return {'channels': [], 'default_channel_id': '', 'remaining_searches': 1, 'max_age_days': 30,
                'description': 'Search this DM for text. Leave channel_id, author, has and cursor blank.'}
    if isinstance(actions.event, discord.Message) and (
        (actions.public and str(actions.channel) in offering.channels)
        or (not actions.public and history_requested(actions.message))
    ):
        return actions.history.descriptor(offering.channels)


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
    from ...gene_controls import requested
    if not isinstance(actions.event, discord.Message):
        return None
    goals = [k for k in ('play', 'volume') if k in offering.offered.get('gene_command', {}).get('commands', {})
             and requested(actions.message, k)]
    if 'web_search' in offering.offered and not actions.pending:
        goals.append('web')
    return {'goals': goals, 'description': CLARIFY} if goals else None


tool('history_search', HISTORY_SEARCH, dict.fromkeys(HISTORY_FIELDS, STRING), Scope.CHANNEL, Effect.READ,
     Verify.NONE, history_search, reads_private=True)
tool('preview_voice', PREVIEW_VOICE, {'voice_notes': STRING}, Scope.OWNER, Effect.PREPARE, Verify.RECEIPT,
     preview_voice, terminal=True)
tool('learning_overview', LEARNING_OVERVIEW, {'channel_id': STRING}, Scope.OWNER, Effect.READ, Verify.NONE,
     learning_overview, reads_private=True)
tool('run_learning', RUN_LEARNING, {'channel_id': STRING}, Scope.OWNER, Effect.EXTERNAL, Verify.RECEIPT,
     run_learning, terminal=True, reads_private=True)
# External: it can write a short-lived research permit (POST /chat/research/start) before the lookup.
tool('web_search', WEB_SEARCH, {'query': STRING}, Scope.WEB, Effect.EXTERNAL, Verify.RECEIPT, web_search)
tool('web_sources', WEB_SOURCES, {'query': STRING}, Scope.WEB, Effect.READ, Verify.NONE, web_sources)
tool('web_refine', WEB_REFINE, {'query': STRING}, Scope.WEB, Effect.READ, Verify.NONE, web_refine)
tool('clarify', CLARIFY, {'goal': {'type': 'string', 'enum': ['play', 'volume', 'web']}, 'question': STRING,
                          'topic': STRING}, Scope.OWN, Effect.WRITE_OWN, Verify.RECEIPT, clarify, terminal=True)
