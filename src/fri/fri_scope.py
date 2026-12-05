"""Tell the kernel when a channel's readability may have changed (I-1, the three-sources bullet).

Evidence read from a channel carries that channel as a source, so a channel that narrows makes it
stale at the sink, but only once its epoch moves. Each gateway listener below calls `notify` for
every channel (and thread under it) whose `everyone_can_read` may have changed, **synchronously and
before its first await**, so the epoch has moved before any send's check. One rule: any change, not
only to restricted; over-approximating is cheap, missing one isn't. `notify` is not
`withdraw_channel`, which withdraws a channel's history.
"""

import discord

from .kernel import epochs
from .kernel.discord_transport import everyone_can_read
from .kernel.ids import ChannelId


def _until_the_kernel_has_it(channel_id: ChannelId) -> None:
    """TEMPORARY: A's `epochs.channel_scope_changed` is not on trunk yet; deleted when it lands."""


def notify(channel_id):
    getattr(epochs, 'channel_scope_changed', _until_the_kernel_has_it)(ChannelId(str(channel_id)))


def _family(channel):
    """The channel and the threads under it: a parent's change reaches its threads."""
    guild = getattr(channel, 'guild', None)
    return [channel.id, *(t.id for t in getattr(guild, 'threads', ()) if t.parent_id == channel.id)]


def _tell(ids):
    for channel_id in dict.fromkeys(ids):
        notify(channel_id)


def channel_updated(before, after):
    """Its own overwrites, its age-restricted flag or a move to another category change the answer; a
    category's overwrites reach every channel and thread in it, whether or not Discord sends their updates."""
    if isinstance(after, discord.CategoryChannel):
        if before.overwrites != after.overwrites:
            _tell(i for child in after.channels for i in _family(child))
    elif everyone_can_read(before) != everyone_can_read(after):
        _tell(_family(after))


def role_updated(before, after):
    """The default role's permissions changed: every channel not readable by everyone now (a cheap
    over-approximation of the ones that changed; the event is rare)."""
    if not after.is_default() or before.permissions == after.permissions:
        return
    channels = [*after.guild.channels, *after.guild.threads]
    _tell(c.id for c in channels if not isinstance(c, discord.CategoryChannel) and not everyone_can_read(c))


def channel_removed(channel):
    _tell(_family(channel))


def thread_removed(thread_id):
    notify(thread_id)


def guild_removed(guild):
    _tell(c.id for c in [*guild.channels, *guild.threads])
