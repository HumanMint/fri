"""Tell the kernel when a channel's readability may have changed (I-1, the three-sources bullet).

Evidence read from a channel carries that channel as a source, so a channel that narrows makes it
stale at the sink, but only once its epoch moves. Each gateway listener below calls `notify` for
every channel (and thread under it) whose `everyone_can_read` may have changed, as **its first await**: the
kernel's entry moves the epoch before it can suspend, so it has moved before any send's check. One rule: any change, not
only to restricted; over-approximating is cheap, missing one isn't. `notify` is not
`withdraw_channel`, which withdraws a channel's history.
"""

import discord

from .kernel import epochs
from .kernel.discord_transport import everyone_can_read, threads_in_guild, threads_under
from .kernel.ids import ChannelId


async def notify(channel_id):
    """The kernel's entry moves the epoch synchronously and never suspends, so a loop of these tells every
    channel before any other task runs."""
    await epochs.channel_scope_changed(ChannelId(str(channel_id)))


def _family(channel):
    """The channel and the threads under it: a parent's change reaches its threads, including ones that left
    the cache (archived) whose evidence is still out there; the transport remembers those."""
    guild = getattr(channel, 'guild', None)
    return [channel.id, *(t.id for t in getattr(guild, 'threads', ()) if t.parent_id == channel.id),
            *threads_under(channel.id)]


async def _tell(ids):
    for channel_id in dict.fromkeys(ids):
        await notify(channel_id)


async def channel_updated(before, after):
    """Its own overwrites, its age-restricted flag or a move to another category change the answer; a
    category's overwrites reach every channel and thread in it, whether or not Discord sends their updates."""
    if isinstance(after, discord.CategoryChannel):
        if before.overwrites != after.overwrites:
            await _tell([after.id, *(i for child in after.channels for i in _family(child))])
    elif everyone_can_read(before) != everyone_can_read(after):
        await _tell(_family(after))


async def role_updated(before, after):
    """The default role's permissions changed: every channel not readable by everyone now (a cheap
    over-approximation of the ones that changed; the event is rare)."""
    if not after.is_default() or before.permissions == after.permissions:
        return
    channels = [*after.guild.channels, *after.guild.threads]
    await _tell(i for c in channels if not everyone_can_read(c) for i in _family(c))


async def channel_removed(channel):
    await _tell(_family(channel))


async def thread_removed(thread_id):
    await notify(thread_id)


async def guild_removed(guild):
    await _tell([*(i for c in [*guild.channels, *guild.threads] for i in _family(c)), *threads_in_guild(guild.id)])
