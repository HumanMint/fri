"""The Discord and Gene tools E owns, registered once (table A of E-tools.md). Bodies still run through
Actions.execute. No spec carries a 'ref' mark yet: E-5 adds them with the receipts."""

import discord

from ...fri_image_request import MAX_REQUEST as MAX_REQUEST
from ...privacy import clean
from .text import (
    CANCEL_TASK as CANCEL_TASK,
)
from .text import (
    CHANNEL_CAPABILITIES as CHANNEL_CAPABILITIES,
)
from .text import (
    GENE_COMMAND,
    GENE_DIAGNOSE,
    READ_RECENT,
    READ_RECENT_INVITED,
)
from .text import (
    IMAGE_SEARCH as IMAGE_SEARCH,
)
from .text import (
    LIST_TASKS as LIST_TASKS,
)
from .text import (
    PLAN_PREPARE as PLAN_PREPARE,
)
from .text import (
    PREPARE_POST as PREPARE_POST,
)
from .text import (
    SCHEDULE_TASK as SCHEDULE_TASK,
)
from .text import (
    WINDOWS as WINDOWS,
)
from .text import (
    WORK_LIST as WORK_LIST,
)
from .text import (
    WORK_READ as WORK_READ,
)
from .text import (
    WORK_SAVE as WORK_SAVE,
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
    from ...fri_image_share import descriptor
    if (actions.agent.state.get('web_search_enabled') and actions.media_allowed and not actions.private_evidence
            and isinstance(actions.event, discord.Message)):
        return descriptor()


def at_home(actions):
    return actions.guild == actions.fri.guild_id and isinstance(actions.event, discord.Message)


async def gene_diagnose(actions, offering):
    return {'description': GENE_DIAGNOSE} if at_home(actions) else None


async def gene_command(actions, offering):
    from ...fri_actions import controls_catalog
    from ...gene_controls import COMMANDS
    if not at_home(actions):
        return None
    catalog = await controls_catalog(actions.fri)
    commands = {key: COMMANDS[key][2] for key in catalog.get('actions', []) if key in COMMANDS}
    return {'commands': commands, 'description': GENE_COMMAND} if commands else None


def valid_command(args, context):
    from ...gene_controls import arguments
    arguments(args['action'], args['argument'])


def of(group, kind):
    """One tool's offer out of a module's available(), which builds a whole group; the group is made once per pass
    (the reminder tools share one clock reading)."""
    async def offer(actions, offering):
        if group not in offering.memo:
            from ... import fri_memory_tools, fri_social, fri_workspace
            offering.memo[group] = {'work': fri_workspace, 'memory': fri_memory_tools}.get(group, fri_social).available(actions)
        return offering.memo[group].get(kind)
    return offer
