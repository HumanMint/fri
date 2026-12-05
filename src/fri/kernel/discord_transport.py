"""The Discord module of the kernel (I-1, D-004): the audience function both directions use and
Discord reads wrapped as evidence. The only kernel file that imports `discord`, and the only place
anything computes an audience from a Discord object or turns a Discord read into a `Readable`.

Reads go through the kernel's fenced helpers (`fenced.py`): this module supplies the message ID,
its author and channel, a live audience callable and the text Fri reads, and never handles a fence.
`None` from a fetch or scan means that evidence is absent (the turn goes on), whether it was never
there, was held back by an erase cutoff, or kept moving during the read."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Mapping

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


def audience_of_target(target, fetched=None, *, owner_id=None) -> Audience:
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


_client = None  # The client `make_transport` was given: the gateway cache `audience_of` reads.


def audience_of(channel_id: ChannelId) -> Audience:
    """Who may read what is said in the channel with this ID, from the gateway cache only (never a fetch).

    Looks the channel up in the installed client's cache (threads and cached DMs included) and
    answers with `audience_of_target`, the one computation of an audience. A channel it can't
    resolve (nothing installed, not cached, or no audience for it) gets the narrowest audience:
    that conversation alone, readable by no one else, so nothing about it can ever be written
    anywhere wider. Never `None`, and never raises for a well-formed `ChannelId`.
    """
    if not isinstance(channel_id, ChannelId):
        raise TypeError("audience_of needs a ChannelId")
    narrowest = Audience.channel(ConversationId(f"public:{channel_id}"), everyone_can_read=False)
    client = _client
    if client is None:
        return narrowest
    try:
        channel = client.get_channel(int(channel_id))
    except (ValueError, TypeError):
        return narrowest
    if channel is None:
        return narrowest
    try:
        return audience_of_target(channel, owner_id=getattr(client, "owner_id", None))
    except Refused:
        return narrowest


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
        lambda: audience_of_target(message.channel, owner_id=owner_id),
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
        lambda: audience_of_target(channel, owner_id=owner_id),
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
        ChannelId(str(channel.id)), lambda: audience_of_target(channel, owner_id=owner_id), scan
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
    return _named(channel.name, {ref}, audience_of_target(channel, owner_id=owner_id))


def role_name(role) -> Readable:
    """A role or custom emoji name: no source, readable by the whole server."""
    return Readable(role.name, set(), Audience.server(), ReadSet())


# ---- the transport (D-004): what is written to Discord, and where -------------------------------

# Called as hook(effect, rendered) just before each request, with the strings that go out (content,
# embeds, components); F's simulation records them. Never the token or headers.
record: list = []

_URL_FIELDS = (("url",), ("image", "url"), ("thumbnail", "url"), ("author", "url"),
               ("author", "icon_url"), ("footer", "icon_url"))
_MENTION_KEYS = frozenset({"everyone", "users", "roles", "replied_user"})
_ALLOWED = {  # the payload keys each op takes; anything else is refused, never sent
    "message.send": {"content", "embeds", "components", "reply_to", "allowed_mentions",
                     "mention_author", "suppress_embeds"},
    "message.reply": {"content", "embeds", "components", "allowed_mentions", "mention_author",
                      "suppress_embeds"},
    "message.edit": {"content", "embeds", "components", "allowed_mentions", "suppress"},
    "message.delete": set(),
    "reaction.add": {"emoji"},
}


@dataclass(frozen=True)
class DiscordReceipt:
    effect_id: str
    op: str
    result: Any


def _mentions(payload) -> discord.AllowedMentions:
    if not set(payload) <= _MENTION_KEYS:
        raise Refused("unknown allowed_mentions key")

    def who(value):  # a bool, or typed IDs
        return value if type(value) is bool else [discord.Object(id=int(i)) for i in value]

    return discord.AllowedMentions(**{k: who(v) if k in ("users", "roles") else v
                                      for k, v in payload.items()})


def _embeds(effect, urls_from_receipts) -> list[dict]:
    out = []
    for i, embed in enumerate(effect.payload.get("embeds", ())):
        for field in _URL_FIELDS:
            node = embed
            for key in field:
                node = node.get(key) if hasattr(node, "get") else None
            if node is not None and ("embeds", i, *field) in effect.readable_paths:
                if node not in urls_from_receipts:
                    raise Refused("an embed link must come from a tool receipt or be fixed")
        out.append(thaw(embed))
    return out


def thaw(value):
    if isinstance(value, Mapping):
        return {k: thaw(v) for k, v in value.items()}
    if isinstance(value, (tuple, frozenset)):
        return [thaw(v) for v in value]
    return value


def _view(effect, view, patterns) -> list[dict]:
    """Set what a member can read on each item from the payload, by custom ID; refuse an item that
    has a visible field the payload doesn't carry, or a custom ID that isn't a registered one."""
    comps = {c.get("custom_id"): (i, c) for i, c in enumerate(effect.payload.get("components", ()))}
    seen, shown = set(), []
    for item in view.children:
        cid = getattr(item, "custom_id", None)
        if getattr(item, "url", None):
            raise Refused("a link button has no payload url")
        if cid is not None and not any(p.fullmatch(cid) for p in patterns):
            raise Refused("the custom ID is not a registered pattern")
        index, comp = comps.get(cid, (None, {})) if cid is not None else (None, {})
        if ("components", index, "custom_id") in effect.readable_paths:
            raise Refused("a custom ID is never member text")
        seen.add(cid)
        for field in ("label", "placeholder", "emoji"):
            if getattr(item, field, None) and field not in comp:
                raise Refused(f"the view's {field} is not in the payload")
            if field in comp:
                setattr(item, field, comp[field])
        if getattr(item, "options", None) and "options" not in comp:
            raise Refused("the view's options are not in the payload")
        if "options" in comp:
            item.options = [discord.SelectOption(
                label=o["label"], value=o.get("value", o["label"]),
                description=o.get("description"), default=o.get("default", False))
                for o in comp["options"]]
        shown.append(thaw(comp))
    if set(comps) - seen:
        raise Refused("a payload component has no item in the view")
    return shown


def make_transport(client, component_ids, *, receipt_urls=lambda: ()):
    """`async (effect, recheck) -> DiscordReceipt`, installed once at startup. `component_ids` are
    the registered custom-ID patterns (regexes that must match a whole ID); `receipt_urls()` the
    links a tool receipt gave (E-4c). The destination is the live channel of the handle, computed
    right before the request, never copied from the grant."""
    global _client
    _client = client
    patterns = [re.compile(p) for p in component_ids]

    async def transport(effect, recheck):
        if not effect.action.startswith("discord."):
            raise Refused("not a Discord action")
        op = effect.action.removeprefix("discord.")
        if op not in _ALLOWED:
            raise Refused(f"no Discord op {op}")
        payload = effect.payload
        if not set(payload) <= _ALLOWED[op]:
            raise Refused("the payload has a key this op does not send")
        target = effect.handles[0]
        view = next((h for h in effect.handles[1:] if isinstance(h, discord.ui.View)), None)
        extra = next((h for h in effect.handles[1:] if isinstance(h, dict)), {})
        channel = target if op == "message.send" else target.channel
        readable_body = ("content",) in effect.readable_paths
        args, kwargs, shown_embeds = [], {}, []
        if "content" in payload:
            if op == "message.edit":
                kwargs["content"] = payload["content"]
            else:
                args.append(payload["content"])
        if "embeds" in payload:
            shown_embeds = _embeds(effect, set(receipt_urls()))
            embeds = [discord.Embed.from_dict(e) for e in shown_embeds]
            kwargs.update({"embed": embeds[0]} if len(embeds) == 1 else {"embeds": embeds})
        if "allowed_mentions" in payload:
            kwargs["allowed_mentions"] = _mentions(payload["allowed_mentions"])
        if "mention_author" in payload:
            kwargs["mention_author"] = payload["mention_author"]
        if "emoji" in payload:
            args.append(payload["emoji"])
        if view is not None:
            components = _view(effect, view, patterns)
            kwargs["view"] = view
        elif "components" in payload:
            raise Refused("components need a view handle")
        else:
            components = []
        if "reply_to" in payload:
            kwargs["reference"] = channel.get_partial_message(int(payload["reply_to"]))
        kwargs.update(extra)  # behavior, e.g. delete_after
        if op in ("message.send", "message.reply"):
            if readable_body and payload.get("suppress_embeds") is not True:
                raise Refused("a body with member text needs suppressed embeds")
            if "suppress_embeds" in payload:
                kwargs["suppress_embeds"] = payload["suppress_embeds"]
        elif op == "message.edit" and readable_body:
            if isinstance(target, discord.Message):  # `suppress` defaults to False and is always sent
                kwargs["suppress"] = True
            elif getattr(getattr(target, "flags", None), "suppress_embeds", None) is not True:
                raise Refused("the edit target's embeds are not known to be suppressed")
        elif "suppress" in payload:
            kwargs["suppress"] = payload["suppress"]
        method = {"message.send": "send", "message.reply": "reply", "message.edit": "edit",
                  "message.delete": "delete", "reaction.add": "add_reaction"}[op]
        call = getattr(target, method)
        # Nothing awaits before this point; the request is the only await.
        recheck(audience_of_target(channel, owner_id=getattr(client, "owner_id", None)))
        rendered = {"op": op, "content": payload.get("content"), "embeds": shown_embeds,
                    "components": components}
        for hook in list(record):
            hook(effect, rendered)
        return DiscordReceipt(effect.effect_id, op, await call(*args, **kwargs))

    return transport
