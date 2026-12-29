"""Public channel readability for profile privacy and channel selection."""

import asyncio
import contextlib
import copy

import discord

PUBLIC_THREADS = (discord.ChannelType.public_thread, discord.ChannelType.news_thread)


@contextlib.asynccontextmanager
async def ahead(*reads):
    """Independent reads started at once, each still awaited where its answer counts, so the first refusal or error is
    the one that came first one by one. None outlives the block, however it ends."""
    tasks = [asyncio.ensure_future(read) for read in reads]
    try:
        yield tasks
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


def with_roles(channel, roles):
    """A copy of the fetched channel whose server has the fetched roles, so permissions_for judges by them."""
    channel, guild = copy.copy(channel), copy.copy(channel.guild)
    guild._roles = {role.id: role for role in roles}
    channel.guild = guild
    return channel


def server_wide(channel, fetched=None) -> bool:
    """Everyone in the server can read it and its history, now. Only such a channel feeds a member's profile.

    A private thread, an age-restricted channel, one the default role can't view or read back, or one that
    keeps out any role or member keeps what was said in it to itself: the default role alone doesn't prove
    everyone can read it (fri #45). Anything Fri can't resolve counts as restricted. A DM is `False`.

    `fetched`: the channel (a thread's parent) as Discord has it, with the server's fetched roles (see
    Agent.can_read), judged instead of the cache, which can lag a new overwrite (fri #97).
    """
    guild = getattr(channel, "guild", None)
    if guild is None:
        return False
    if isinstance(channel, discord.Thread):
        if channel.type not in PUBLIC_THREADS:
            return False
        channel = channel.parent
    if fetched is not None:
        channel, guild = fetched, getattr(fetched, "guild", None)
    is_nsfw = getattr(channel, "is_nsfw", None)
    if channel is None or not callable(is_nsfw) or is_nsfw():
        return False
    try:
        everyone = channel.permissions_for(guild.default_role)
        if not (everyone.view_channel and everyone.read_message_history):
            return False
        for overwrite in channel.overwrites.values():
            deny = overwrite.pair()[1]
            if deny.view_channel or deny.read_message_history:
                return False
    except (AttributeError, TypeError):
        return False
    return True
