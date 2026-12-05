"""The Discord module of the kernel (I-1, D-004): the audience function both directions use and
Discord reads wrapped as evidence. The only kernel file that imports `discord`, and the only place
anything computes an audience from a Discord object or turns a Discord read into a `Readable`.

Reads go through the kernel's fenced helpers (`fenced.py`): this module supplies the message ID,
its author and channel, a live audience callable and the text Fri reads, and never handles a fence.
`None` from a fetch or scan means that evidence is absent (the turn goes on), whether it was never
there, was held back by an erase cutoff, or kept moving during the read."""

from __future__ import annotations

import discord

from . import epochs
from .audience import Audience
from .evidence import Readable, ReadSet, SourceRef
from .fenced import fenced_fetch, fenced_scan, from_cache
from .ids import ChannelId, ConversationId, MessageId, UserId
from .policy import Refused

PUBLIC_THREADS = (discord.ChannelType.public_thread, discord.ChannelType.news_thread)


def everyone_can_read(channel, fetched=None) -> bool:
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


def audience_of(target, fetched=None, *, owner_id=None) -> Audience:
    """Who may read what is said in `target` (a channel, thread or DM), from the live object.

    A DM is bound to its member (the owner's DM is `Audience.owner`); a guild channel or thread is
    a CHANNEL audience with `everyone_can_read` from the function above. Anything else (a target
    that is neither) is `Refused`: there is no audience to check a write against.
    A private interaction response is the member's own (`Audience.own`): that op is E-4b's.
    """
    if getattr(target, "guild", None) is None:
        recipient = getattr(target, "recipient", None)
        if not isinstance(target, discord.DMChannel) or recipient is None:
            raise Refused("no audience for this target")
        member = UserId(str(recipient.id))
        if owner_id is not None and str(owner_id) == str(member):
            return Audience.owner(member)
        return Audience.dm(member, ConversationId(f"private:{target.id}"))
    return Audience.channel(
        ConversationId(f"public:{target.id}"), everyone_can_read=everyone_can_read(target, fetched)
    )


# ---- what Fri reads from a message ----------------------------------------------------------


def message_text(message) -> str:
    """Content, the embeds' (card) text, attachment names and forwarded snapshot text."""

    def embed_text(embed) -> list[str]:
        d = embed.to_dict()
        parts = [d.get("title"), d.get("description"), (d.get("footer") or {}).get("text")]
        parts += [p for f in d.get("fields", ()) for p in (f.get("name"), f.get("value"))]
        return [p for p in parts if p]

    parts = [message.content or ""]
    for embed in message.embeds:
        parts += embed_text(embed)
    parts += [a.filename for a in message.attachments]
    for snapshot in getattr(message, "message_snapshots", None) or ():
        parts.append(snapshot.content or "")
        for embed in snapshot.embeds:
            parts += embed_text(embed)
    return "\n".join(p for p in parts if p)


def _ids(message) -> tuple[MessageId, UserId, ChannelId]:
    return (
        MessageId(str(message.id)),
        UserId(str(message.author.id)),
        ChannelId(str(message.channel.id)),
    )


def cached_message(message, *, value=message_text, owner_id=None) -> Readable:
    """A message from the gateway cache, as evidence (no await, so no retry)."""
    message_id, author_id, channel_id = _ids(message)
    return from_cache(
        value(message),
        message_id,
        author_id,
        channel_id,
        lambda: audience_of(message.channel, owner_id=owner_id),
    )


async def fetch_message(
    channel, message_id, *, value=message_text, held_back=None, owner_id=None
) -> Readable | None:
    """Fetch one message by ID. `held_back(message_id, author_id) -> bool` is the caller's erase
    cutoff test (`fri_memory.before_erasure` on the author's cutoff): a held-back message is
    absent. discord.py's errors (`NotFound`, `Forbidden`) propagate, as at call sites today."""

    async def fetch():
        message = await channel.fetch_message(message_id)
        mid, author_id, _ = _ids(message)
        held = held_back is not None and held_back(mid, author_id)
        return (None if held else value(message)), author_id  # `message_text` is never None

    got = await fenced_fetch(
        MessageId(str(message_id)),
        ChannelId(str(channel.id)),
        lambda: audience_of(channel, owner_id=owner_id),
        fetch,
    )
    return None if got is None or got.value is None else got


async def scan_messages(
    channel, messages, *, value=message_text, held_back=None, owner_id=None
) -> tuple[Readable, ...] | None:
    """Scan history, pins or search pages: `messages()` is an async callable returning the
    discord.py messages. Each is wrapped except one `held_back` holds (older than its author's erase
    cutoff), so a message from before a forget-me is not wrapped fresh."""

    async def scan():
        out = []
        for message in await messages():
            mid, author_id, _ = _ids(message)
            if held_back is None or not held_back(mid, author_id):
                out.append((mid, author_id, value(message)))
        return out

    return await fenced_scan(
        ChannelId(str(channel.id)), lambda: audience_of(channel, owner_id=owner_id), scan
    )


# ---- names, from the gateway cache (sync, no fence) --------------------------------------------


def _named(text: str, refs: set[SourceRef], audience: Audience) -> Readable:
    return Readable(text, refs, audience, ReadSet({(r, epochs.current(r)) for r in refs}))


def member_name(member) -> Readable:
    """A display name or nickname: source `member`, readable by the whole server."""
    ref = SourceRef("member", str(member.id))
    return _named(member.display_name, {ref}, Audience.server())


def channel_name(channel, *, owner_id=None) -> Readable:
    """A channel or thread name: source `channel`, with the audience of that channel, so a
    restricted channel's name is refused in an open channel's payload."""
    ref = SourceRef("channel", str(channel.id))
    return _named(channel.name, {ref}, audience_of(channel, owner_id=owner_id))


def role_name(role) -> Readable:
    """A role or custom emoji name: no source, readable by the whole server."""
    return Readable(role.name, set(), Audience.server(), ReadSet())
