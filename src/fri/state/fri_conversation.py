"""Bounded live conversation evidence. Evidence never supplies general tool authority."""

import re
import time

from pydantic import BaseModel, ConfigDict, Field

from .fri_context import ChatSource, addressed_content
from .gene_controls import arguments, requested
from .privacy import clean

BURST_SECONDS = 5
MAX_MESSAGES = 5
MAX_TEXT = 4000
REPLY_SECONDS = 7 * 86400
PERSISTENT_MODEL_WRITES = frozenset({'work_save', 'prepare_post', 'preview_voice', 'reminder_prepare', 'plan_prepare'})


class SourceText(BaseModel):
    model_config = ConfigDict(extra='forbid')
    source: ChatSource
    text: str = Field(min_length=1, max_length=MAX_TEXT)


def checked_burst(rows, source, text, *, fresh=False):
    """Validate actual individual inputs; never manufacture one concatenated event."""
    if not rows:
        return []
    if len(rows) > MAX_MESSAGES:
        raise ValueError('Send at most five short messages together.')
    source = ChatSource.model_validate(source)
    entries = [SourceText.model_validate(row) for row in rows]
    previous = None
    for entry in entries:
        item = entry.source.check(source.guild_id or 'dm', 'private:'+source.channel_id if source.guild_id is None
                                  else 'public:'+source.channel_id, source.user_id)
        if item.kind != 'discord_message' or clean(entry.text, MAX_TEXT) != entry.text:
            raise ValueError('Burst evidence must be clean Discord message text')
        if previous is not None and int(item.id) <= previous:
            raise ValueError('Burst messages must be distinct and ordered')
        previous = int(item.id)
    if (entries[-1].source != source or entries[-1].text != text or
            sum(len(row.text) for row in entries) > MAX_TEXT or
            (entries[-1].source.timestamp()-entries[0].source.timestamp()).total_seconds() > BURST_SECONDS or
            (fresh and not -5 <= time.time()-source.timestamp().timestamp() <= 300)):
        raise ValueError('Burst evidence does not match the current message')
    return [row.model_dump() for row in entries]


def burst_continuation(origin, source, text, action, argument, revision, bot_id=''):
    """An incomplete real request plus its exact answer can use the existing handoff."""
    if not origin or action not in ('play', 'volume'):
        return None
    try:
        source = ChatSource.model_validate(source)
        rows = checked_burst([origin, {'source': source.model_dump(), 'text': text}], source, text, fresh=True)
        original = rows[0]
        visible = addressed_content(original['text'], bot_id)
        verb = r'(?:play|queue|put on|add)' if action == 'play' else r'(?:volume|set (?:the )?volume)'
        prefix = r'(?:(?:hey|yo|bro|ok|okay|fri|please|pls|plz|gene)[\s,:.!]+)*'
        request = r'(?:(?:can|could|would|will) (?:you|u) )?'
        if not requested(visible, action) or not re.fullmatch(prefix+request+verb+r'[\s?!.]*', visible, re.I):
            return None
        answer = ' '.join(addressed_content(text, bot_id).split())
        from .fri_pending import cancelled
        if cancelled(text) or answer.casefold() != ' '.join(argument.split()).casefold():
            return None
        arguments(action, argument)
        return {'goal': action, 'source': original['source'], 'request_text': original['text'],
                'revision': revision, 'burst': True}
    except (ValueError, KeyError, TypeError):
        return None
