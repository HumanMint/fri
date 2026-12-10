"""Author and event provenance supplied by the Discord harness, never by the model."""

from .state.fri_context import ChatSource as ChatSource
from .state.fri_context import addressed_content as addressed_content
from .state.fri_context import discord_source as discord_source


def source_identity(source):
    """Which event and author a source names, without the author's display name."""
    data = source.model_dump() if isinstance(source, ChatSource) else dict(source)
    data.pop('display_name', None)
    return data


def same_source(first, second):
    return source_identity(first) == source_identity(second)
