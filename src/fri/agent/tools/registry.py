"""The tools Fri can call, registered once in the order the prompt's bytes depend on.

Each ToolSpec carries what the model reads (name, description, parameters), what offers it this turn, what runs it,
and the policy flags the turn runner reads. A tool plugs in with register().
"""
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from ...fri_history_search import FIELDS as HISTORY_FIELDS
from ...fri_image_request import MAX_REQUEST
from ...fri_memory import CATEGORIES
from ...surface.tools import specs as surface
from ...surface.tools import text as surface_text
from . import specs as agent
from . import text
from .schema import within


@dataclass
class Offering:
    offered: dict
    channels: dict
    memo: dict


@dataclass(frozen=True)
class ToolSpec:
    name: str
    description: str                          # Static description only (prompt-cache stable)
    parameters: dict[str, dict[str, Any]]     # JSON Schema property map
    offer: Callable                           # async (actions, offering) -> dict | None
    execute: Callable | None = None           # async (actions, action) -> dict
    required: tuple[str, ...] | None = None   # None => tuple(parameters); explicit tuple allows optional args
    validate: Callable | None = None          # (args, context) -> None; raises ValueError/Refused
    terminal: bool = False
    persistent_write: bool = False
    read_only_after_history: bool = False
    revoked_after_private_read: bool = False
    prose_fields: tuple[str, ...] = ()
    outside_allowed: bool = False

    @property
    def required_fields(self) -> tuple[str, ...]:
        return tuple(self.parameters) if self.required is None else self.required


TOOLS: dict[str, ToolSpec] = {}


def register(spec: ToolSpec) -> ToolSpec:
    if spec.name in TOOLS:
        raise ValueError(f'Tool {spec.name} is already registered')
    TOOLS[spec.name] = spec
    return spec


def method(name):
    """A tool run by the Actions method of that name."""
    async def run(actions, action):
        return await getattr(actions, name)(action)
    return run


def module(name):
    """A tool run by the execute() of fri_social or fri_workspace."""
    async def run(actions, action):
        from ... import fri_memory_tools, fri_social, fri_workspace
        return await {'work': fri_workspace, 'memory': fri_memory_tools}.get(name, fri_social).execute(actions, action)
    return run


async def server(actions, action):
    from ... import fri_server
    return await fri_server.execute(actions, action)


def on_server(kind):
    async def offer(actions, offering):
        from ... import fri_server
        return fri_server.available(actions).get(kind)
    return offer


async def history(actions, action):
    return await actions.history.execute(action, actions.live, dm=actions.dm)


async def image(actions, action):
    return await actions.image_share.execute(action.get('query'))


async def control(actions, action):
    return await actions.control(action, actions.live)


async def diagnose(actions, action):
    return await actions.diagnose(action.get('bot', 'gene'))


STRING, INTEGER = {'type': 'string'}, {'type': 'integer'}
CHANNEL, QUERY = {'channel_id': STRING}, {'query': STRING}
HEX, DIGITS = r'(?:[a-f0-9]{32})?', r'[0-9]{0,25}'
for _spec in (
    ToolSpec('read_recent', surface_text.READ_RECENT, {**CHANNEL, 'window': {'type': 'string', 'enum': list(surface_text.WINDOWS)}},
             surface.read_recent, method('read_recent'), validate=within(channel_id=25), read_only_after_history=True),
    ToolSpec('history_search', text.HISTORY_SEARCH, dict.fromkeys(HISTORY_FIELDS, STRING), agent.history_search,
             history, validate=agent.valid_history, read_only_after_history=True),
    ToolSpec('preview_voice', text.PREVIEW_VOICE, {'voice_notes': STRING}, agent.preview_voice, method('preview_voice'),
             validate=within(voice_notes=1500), terminal=True, persistent_write=True, revoked_after_private_read=True),
    ToolSpec('learning_overview', text.LEARNING_OVERVIEW, CHANNEL, agent.learning_overview, method('learning'),
             validate=within(channel_id=25), read_only_after_history=True),
    ToolSpec('run_learning', text.RUN_LEARNING, CHANNEL, agent.run_learning, method('learning'),
             validate=within(channel_id=25), terminal=True),
    ToolSpec('web_search', text.WEB_SEARCH, QUERY, agent.web_search, method('web_search'),
             validate=within(query=240), outside_allowed=True),
    ToolSpec('image_search', surface_text.IMAGE_SEARCH, QUERY, surface.image_search, image,
             validate=within(query=MAX_REQUEST), terminal=True, revoked_after_private_read=True),
    ToolSpec('web_sources', text.WEB_SOURCES, QUERY, agent.web_sources, method('web_sources'),
             validate=within(query=240), read_only_after_history=True, outside_allowed=True),
    ToolSpec('gene_diagnose', surface_text.GENE_DIAGNOSE,
             {**CHANNEL, 'bot': {'type': 'string', 'enum': ['gene', 'fri']}}, surface.gene_diagnose, diagnose,
             validate=within(channel_id=25), terminal=True),
    ToolSpec('gene_command', surface_text.GENE_COMMAND, {'action': STRING, 'argument': STRING}, surface.gene_command, control,
             validate=surface.valid_command),
    ToolSpec('work_list', surface_text.WORK_LIST, {'work_id': STRING}, surface.of('work', 'work_list'), module('work'),
             validate=within(work_id=HEX), read_only_after_history=True),
    ToolSpec('work_read', surface_text.WORK_READ, {'work_id': STRING}, surface.of('work', 'work_read'), module('work'),
             validate=within(work_id=HEX), read_only_after_history=True),
    ToolSpec('work_save', surface_text.WORK_SAVE, {'work_id': STRING, 'version': INTEGER, 'title': STRING, 'body': STRING,
                                              'state': {'type': 'string', 'enum': ['open', 'completed', 'cancelled']}},
             surface.of('work', 'work_save'), module('work'), validate=within(work_id=HEX, version=(0, 1000000)),
             persistent_write=True, revoked_after_private_read=True),
    ToolSpec('channel_capabilities', surface_text.CHANNEL_CAPABILITIES, CHANNEL, surface.of('work', 'channel_capabilities'),
             module('work'), validate=within(channel_id=DIGITS), read_only_after_history=True),
    ToolSpec('prepare_post', surface_text.PREPARE_POST, {'work_id': STRING, 'version': INTEGER, 'channel_id': STRING},
             surface.of('work', 'prepare_post'), module('work'),
             validate=within(work_id=HEX, version=(0, 1000000), channel_id=DIGITS),
             terminal=True, persistent_write=True, revoked_after_private_read=True),
    ToolSpec('schedule_task', surface_text.SCHEDULE_TASK,
             {'task_kind': {'type': 'string', 'enum': ['remind', 'agent_task', 'checkin']}, 'body': STRING,
              'local_time': STRING, 'timezone': STRING},
             surface.of('social', 'schedule_task'), module('social'), validate=within(body=600),
             persistent_write=True, revoked_after_private_read=True),
    ToolSpec('list_tasks', surface_text.LIST_TASKS, {'include_recent': {'type': 'boolean'}}, surface.of('social', 'list_tasks'),
             module('social'), required=(), read_only_after_history=True),
    ToolSpec('cancel_task', surface_text.CANCEL_TASK, {'task_id': STRING}, surface.of('social', 'cancel_task'), module('social'),
             validate=within(task_id='[a-f0-9]{32}'), revoked_after_private_read=True),
    ToolSpec('plan_prepare', surface_text.PLAN_PREPARE, {'title': STRING, 'local_times': STRING, 'timezone': STRING},
             surface.of('social', 'plan_prepare'), module('social'),
             terminal=True, persistent_write=True, revoked_after_private_read=True),
    ToolSpec('clarify', text.CLARIFY, {'goal': {'type': 'string', 'enum': ['play', 'volume', 'web']}, 'question': STRING,
                                        'topic': STRING}, agent.clarify, method('clarify'), validate=agent.valid_clarify,
             terminal=True, revoked_after_private_read=True, prose_fields=('question',)),
    ToolSpec('web_refine', text.WEB_REFINE, QUERY, agent.web_refine, method('web_refine'), validate=within(query=240)),
    ToolSpec('search_memory', text.SEARCH_MEMORY, {**QUERY, 'scope': {'type': 'string', 'enum': ['all', 'turns', 'notes', 'summary']}},
             surface.of('memory', 'search_memory'), module('memory'), required=('query',), validate=within(query=120), read_only_after_history=True),
    ToolSpec('remember', text.REMEMBER, {'category': {'type': 'string', 'enum': list(CATEGORIES)}, 'note': STRING}, surface.of('memory', 'remember'),
             module('memory'), validate=within(note=180), revoked_after_private_read=True),
    ToolSpec('forget', text.FORGET, {'note': STRING, 'category': {'type': 'string', 'enum': ['', *CATEGORIES]}}, surface.of('memory', 'forget'),
             module('memory'), required=('note',), validate=within(note=180), revoked_after_private_read=True),
    ToolSpec('server_look', surface_text.SERVER_LOOK, {}, on_server('server_look'), server, read_only_after_history=True),
    ToolSpec('open_thread', surface_text.OPEN_THREAD, {'title': STRING}, on_server('open_thread'), server,
             persistent_write=True, revoked_after_private_read=True),
    ToolSpec('make_poll', surface_text.MAKE_POLL, {'question': STRING, 'answers': STRING, 'hours': INTEGER, 'multiple': {'type': 'boolean'}},
             on_server('make_poll'), server, persistent_write=True, revoked_after_private_read=True),
    # Carries no words of its own, so a reply's quoted post, which it pins, doesn't withdraw it.
    ToolSpec('pin_message', surface_text.PIN_MESSAGE, {}, on_server('pin_message'), server),
):
    register(_spec)
