"""Ordered tool definitions shared by offers, validation and schema generation."""
from dataclasses import dataclass

from ...surface.tools import specs as surface
from . import specs as agent


@dataclass
class Offering:
    offered: dict
    channels: dict
    memo: dict

@dataclass(frozen=True)
class Tool:
    description: str
    args: dict
    offer: object
    terminal: bool = False

TOOLS = {
    'read_recent': Tool(surface.READ_RECENT, {'channel_id': surface.STRING, 'window': {'type': 'string', 'enum': list(surface.WINDOWS)}}, surface.read_recent),
    'history_search': Tool(agent.HISTORY_SEARCH, dict.fromkeys(agent.HISTORY_FIELDS, agent.STRING), agent.history_search),
    'preview_voice': Tool(agent.PREVIEW_VOICE, {'voice_notes': agent.STRING}, agent.preview_voice, True),
    'learning_overview': Tool(agent.LEARNING_OVERVIEW, {'channel_id': agent.STRING}, agent.learning_overview),
    'run_learning': Tool(agent.RUN_LEARNING, {'channel_id': agent.STRING}, agent.run_learning, True),
    'web_search': Tool(agent.WEB_SEARCH, {'query': agent.STRING}, agent.web_search),
    'image_search': Tool(surface.IMAGE_SEARCH, {'query': {'type': 'string', 'maxLength': surface.MAX_REQUEST}}, surface.image_search, True),
    'web_sources': Tool(agent.WEB_SOURCES, {'query': agent.STRING}, agent.web_sources),
    'gene_diagnose': Tool(surface.GENE_DIAGNOSE, {'channel_id': surface.STRING}, surface.gene_diagnose, True),
    'gene_command': Tool(surface.GENE_COMMAND, {'action': surface.STRING, 'argument': surface.STRING}, surface.gene_command, True),
    'work_list': Tool(surface.WORK_LIST, {'work_id': surface.STRING}, surface.of('work', 'work_list')),
    'work_read': Tool(surface.WORK_READ, {'work_id': surface.STRING}, surface.of('work', 'work_read')),
    'work_save': Tool(surface.WORK_SAVE, {'work_id': surface.STRING, 'version': surface.INTEGER, 'title': surface.STRING, 'body': surface.STRING, 'state': surface.STRING}, surface.of('work', 'work_save')),
    'channel_capabilities': Tool(surface.CHANNEL_CAPABILITIES, {'channel_id': surface.STRING}, surface.of('work', 'channel_capabilities')),
    'prepare_post': Tool(surface.PREPARE_POST, {'work_id': surface.STRING, 'version': surface.INTEGER, 'channel_id': surface.STRING}, surface.of('work', 'prepare_post'), True),
    'reminder_prepare': Tool(surface.REMINDER_PREPARE, {'body': surface.STRING, 'local_time': surface.STRING, 'timezone': surface.STRING}, surface.of('social', 'reminder_prepare'), True),
    'reminder_list': Tool(surface.REMINDER_LIST, {'reminder_id': surface.STRING}, surface.of('social', 'reminder_list')),
    'reminder_cancel': Tool(surface.REMINDER_CANCEL, {'reminder_id': surface.STRING}, surface.of('social', 'reminder_cancel')),
    'plan_prepare': Tool(surface.PLAN_PREPARE, {'title': surface.STRING, 'local_times': surface.STRING, 'timezone': surface.STRING}, surface.of('social', 'plan_prepare'), True),
    'clarify': Tool(agent.CLARIFY, {'goal': {'type': 'string', 'enum': ['play', 'volume', 'web']}, 'question': agent.STRING, 'topic': agent.STRING}, agent.clarify, True),
    'web_refine': Tool(agent.WEB_REFINE, {'query': agent.STRING}, agent.web_refine),
}
