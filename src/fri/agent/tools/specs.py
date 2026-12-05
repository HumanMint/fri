"""The tools B and the shared kinds own, registered once. Their bodies still run through Actions.execute."""

import discord

from ...fri_history_search import FIELDS as HISTORY_FIELDS
from ...fri_history_search import requested as history_requested
from . import Effect, Scope, ToolSpec, Verify, legacy_run, register

STRING = {'type': 'string'}
HISTORY_SEARCH = ('Search old server messages for the current question. Choose a short natural '
                'keyword/phrase (watched, played, recommend, or a specific title), or empty query for an '
                'author/date search. author is a name/mention from the question, me, or empty. '
                'after/before are YYYY-MM-DD UTC dates or empty; before is exclusive. has is image, video, '
                'file, link or sticker for a post that carries one (a meme, a clip), else empty; up to four '
                'images found are looked at. At most two '
                '10-hit pages this turn, five excerpts each. If needed, repeat with the exact returned '
                'cursor and unchanged fields for older matches, or refine the query with cursor="". '
                'Only listed channels; public queries stay in the current channel. Ask which channel '
                'in a DM if unclear. Old bot replies are excluded; never save archive discoveries.')
WEB_SEARCH_HEAD = ('Look up current public facts with live web access and sources. '
                   'query is a short exact public question from the current message or pending web topic')
WEB_SEARCH_AGAIN = ", or the speaker's own earlier message here when they ask to look again. "
WEB_SEARCH_TAIL = ('Include what the user wants to know, not just a generic keyword. '
                   'The isolated researcher can rewrite queries.')
WEB_SEARCH = WEB_SEARCH_HEAD + '. ' + WEB_SEARCH_TAIL
WEB_SEARCH_OUTSIDE = ('Look up current public facts with sources. '
                      'query must be a short exact public question from the current message. '
                      'Never export nearby chat, captions, images, member details or private context.')
WEB_SOURCES = ('Show sources from saved public research in this conversation. '
               'query="" means latest; otherwise use an exact saved query. No new search.')
WEB_SOURCES_OUTSIDE = ('Show retained public sources in this conversation. '
                       'query="" means latest; otherwise use an exact saved query. No new search.')
WEB_REFINE = ('If the lookup did not answer the actual question, investigate further '
              'using public sources. query="". One refinement only; no private context is exported.')
PREVIEW_VOICE = ('Prepare an owner-only voice/personality settings preview. '
                 'No coding request; nothing is saved until Apply. voice_notes is the complete replacement style preference.')
LEARNING_OVERVIEW = 'Read the latest learning reports and summaries. channel_id="".'
RUN_LEARNING = 'Run one learning pass only when explicitly requested, within the existing budget. channel_id="".'
CLARIFY = ('Ask ONE necessary question and hold this request for 5 minutes. '
           'For play/volume, topic="". For web, topic is the original public QUESTION as an exact current-message excerpt. '
           'question is the short reply shown to the member. Do not ask again when their answer resolves it.')
CLARIFY_PRIVATE = ('Ask for the song or numeric volume explicitly requested in the current member message. '
                   'The harness supplies a fixed question; no referenced text may be retained. topic="".')


async def history_search(actions, offering):
    if isinstance(actions.event, discord.Message) and history_requested(actions.message):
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


def tool(name, description, args, scope, effect, verify, offer, **flags):
    register(ToolSpec(name, description, args, scope, effect, verify, offer, **flags), legacy_run)


tool('history_search', HISTORY_SEARCH, dict.fromkeys(HISTORY_FIELDS, STRING), Scope.CHANNEL, Effect.READ,
     Verify.NONE, history_search, reads_private=True)
tool('preview_voice', PREVIEW_VOICE, {'voice_notes': STRING}, Scope.OWNER, Effect.PREPARE, Verify.RECEIPT,
     preview_voice, terminal=True)
tool('learning_overview', LEARNING_OVERVIEW, {'channel_id': STRING}, Scope.OWNER, Effect.READ, Verify.NONE,
     learning_overview, reads_private=True)
tool('run_learning', RUN_LEARNING, {'channel_id': STRING}, Scope.OWNER, Effect.EXTERNAL, Verify.RECEIPT,
     run_learning, terminal=True, reads_private=True)
tool('web_search', WEB_SEARCH, {'query': STRING}, Scope.WEB, Effect.READ, Verify.NONE, web_search)
tool('web_sources', WEB_SOURCES, {'query': STRING}, Scope.WEB, Effect.READ, Verify.NONE, web_sources)
tool('web_refine', WEB_REFINE, {'query': STRING}, Scope.WEB, Effect.READ, Verify.NONE, web_refine)
tool('clarify', CLARIFY, {'goal': {'type': 'string', 'enum': ['play', 'volume', 'web']}, 'question': STRING,
                          'topic': STRING}, Scope.OWN, Effect.WRITE_OWN, Verify.RECEIPT, clarify, terminal=True)
