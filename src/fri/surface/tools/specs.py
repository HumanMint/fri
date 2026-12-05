"""The Discord and Gene tools E owns, registered once (table A of E-tools.md). Bodies still run through
Actions.execute. No spec carries a 'ref' mark yet: E-5 adds them with the receipts."""

import discord

from ...agent.tools import Effect, Scope, ToolSpec, Verify, legacy_run, register
from ...fri_image_request import MAX_REQUEST
from ...privacy import clean
from .text import (
    CHANNEL_CAPABILITIES,
    GENE_COMMAND,
    GENE_DIAGNOSE,
    IMAGE_SEARCH,
    PLAN_PREPARE,
    PREPARE_POST,
    READ_RECENT,
    READ_RECENT_INVITED,
    REMINDER_CANCEL,
    REMINDER_LIST,
    REMINDER_PREPARE,
    WINDOWS,
    WORK_LIST,
    WORK_READ,
    WORK_SAVE,
)

STRING = {'type': 'string'}
INTEGER = {'type': 'integer'}


async def read_recent(actions, offering):
    from ...fri_actions import CATCH_UP, PINNED, posts_in
    # A forum holds threads, not posts: its threads are listed, the forum itself isn't read.
    readable = {k: v for k, v in (await actions.channels(around=True)).items() if posts_in(v)}
    # A forum's threads can be all there is to read, so fall back to the first of those.
    default = next((k for k, v in offering.channels.items() if posts_in(v)), next(iter(readable), None))
    if default is None:
        return None

    def listed(key, channel):
        row = {'channel_id': key, 'name': clean(channel.name, 60)}
        if isinstance(channel, discord.Thread) and channel.parent:
            row['thread_in'] = clean(channel.parent.name, 60)
        return row
    offer = {'channels': [listed(k, v) for k, v in readable.items()], 'default_channel_id': default,
             'limit': 20, 'max_age_days': 7, 'description': READ_RECENT,
             'windows': {'recent': 'the read described above', 'since_my_last_message': CATCH_UP, 'pins': PINNED}}
    if actions.invitation:
        offer.update(limit=12, max_age_days=6/24, description=READ_RECENT_INVITED)
    return offer


async def image_search(actions, offering):
    from ...fri_image_share import descriptor, requested
    if (actions.agent.state.get('web_search_enabled') and actions.media_allowed and not actions.private_evidence
            and isinstance(actions.event, discord.Message) and requested(actions.message)):
        return descriptor()


def at_home(actions):
    return actions.guild == actions.fri.guild_id and isinstance(actions.event, discord.Message)


async def gene_diagnose(actions, offering):
    return {'description': GENE_DIAGNOSE} if at_home(actions) else None


async def gene_command(actions, offering):
    from ...gene_controls import COMMANDS
    if not at_home(actions):
        return None
    catalog = await actions.fri.api('GET', '/controls/catalog')
    commands = {key: COMMANDS[key][2] for key in catalog.get('actions', []) if key in COMMANDS}
    return {'commands': commands, 'description': GENE_COMMAND} if commands else None


def of(group, kind):
    """One tool's offer out of a module's available(), which builds a whole group; the group is made once per pass
    (the reminder tools share one clock reading)."""
    async def offer(actions, offering):
        if group not in offering.memo:
            from ... import fri_social, fri_workspace
            offering.memo[group] = (fri_workspace if group == 'work' else fri_social).available(actions)
        return offering.memo[group].get(kind)
    return offer


def tool(name, description, args, scope, effect, verify, offer, **flags):
    register(ToolSpec(name, description, args, scope, effect, verify, offer, **flags), legacy_run)


R, S = Effect.READ, Verify.NONE
tool('read_recent', READ_RECENT, {'channel_id': STRING, 'window': {'type': 'string', 'enum': list(WINDOWS)}},
     Scope.CHANNEL, R, S, read_recent, reads_private=True)
tool('image_search', IMAGE_SEARCH, {'query': {'type': 'string', 'maxLength': MAX_REQUEST}}, Scope.WEB,
     Effect.SEND, Verify.RECEIPT, image_search, terminal=True)
tool('gene_diagnose', GENE_DIAGNOSE, {'channel_id': STRING}, Scope.GENE, Effect.EXTERNAL, Verify.RECEIPT,
     gene_diagnose, terminal=True)
tool('gene_command', GENE_COMMAND, {'action': STRING, 'argument': STRING}, Scope.GENE, Effect.EXTERNAL,
     Verify.RECEIPT, gene_command, terminal=True)
tool('work_list', WORK_LIST, {'work_id': STRING}, Scope.OWN, R, S, of('work', 'work_list'))
tool('work_read', WORK_READ, {'work_id': STRING}, Scope.OWN, R, S, of('work', 'work_read'))
tool('work_save', WORK_SAVE, {'work_id': STRING, 'version': INTEGER, 'title': STRING, 'body': STRING,
                                           'state': STRING}, Scope.OWN, Effect.WRITE_OWN, Verify.RECEIPT,
     of('work', 'work_save'))
tool('channel_capabilities', CHANNEL_CAPABILITIES, {'channel_id': STRING}, Scope.OWNER, R, S,
     of('work', 'channel_capabilities'))
tool('prepare_post', PREPARE_POST, {'work_id': STRING, 'version': INTEGER, 'channel_id': STRING},
     Scope.OWNER, Effect.PREPARE, Verify.RECEIPT, of('work', 'prepare_post'), terminal=True)
tool('reminder_prepare', REMINDER_PREPARE, {'body': STRING, 'local_time': STRING, 'timezone': STRING},
     Scope.OWN, Effect.PREPARE, Verify.RECEIPT, of('social', 'reminder_prepare'), terminal=True)
tool('reminder_list', REMINDER_LIST, {'reminder_id': STRING}, Scope.OWN, R, S,
     of('social', 'reminder_list'))
tool('reminder_cancel', REMINDER_CANCEL, {'reminder_id': STRING}, Scope.OWN, Effect.WRITE_OWN,
     Verify.RECEIPT, of('social', 'reminder_cancel'))
tool('plan_prepare', PLAN_PREPARE, {'title': STRING, 'local_times': STRING, 'timezone': STRING},
     Scope.OWN, Effect.PREPARE, Verify.RECEIPT, of('social', 'plan_prepare'), terminal=True)
