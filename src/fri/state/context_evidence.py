"""`state.chat.context_evidence` (A-3b slice 1; D-016, D-017): `/chat/context`'s response as evidence.

Pure code only: `split_context` turns the route's JSON into `(slot, value, sources, audience)`, and the facade
hands the last three to the kernel's `fenced_store_read`, which wraps them. Nothing here builds a
`Readable`, takes a fence or touches the store.

Sources are coarse (no store change). Every part carries a floor (D-021): the speaker's `member`,
`("server_memory", guild)` and a `("conversation_memory", conversation)` for each conversation its rows
came from (over-approximated to the selected conversation for facts, requests, loops, research and
the revision), so a withdrawal the response has no ids for still reaches it. Rows add what they name: message ids, a saved answer's id,
provenance members, an origin channel. A turn row has no id of its own in the response, so it has no
`turn` ref (its source and burst messages stand in).

Known limits: a fact's `source_url` may name a restricted channel (D-017, settled when facts move
into the one memory store); a legacy turn (`source.kind == 'legacy_unverified'`) names no message."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable

from ..kernel.audience import Audience
from ..kernel.epochs import Stale
from ..kernel.evidence import Readable, SourceRef
from ..kernel.ids import ChannelId, ConversationId, UserId

# settings: plain values
PLAIN = ("model", "effort", "provider", "model_provider", "claude_chat_model", "claude_spend_guard")


@dataclass(frozen=True)
class ContextEvidence:
    """Each field is named like its top-level key in `/chat/context`; `keys` holds the response's keys
    in its order, and a field whose key is in `keys` is never `None` (a part that is empty today is an
    empty tuple or a `Readable` of today's empty value). `personal_memory` is the dict without its
    notes, which come as `personal_memory_notes`, a `Readable` each; put back last, they rebuild the
    dict's bytes. `profile_origins` and `note_sources` hold one `Readable` per note, in the notes' order."""

    keys: tuple[str, ...]
    pending: Readable | None = None
    turns: tuple[Readable, ...] | None = None
    facts: Readable | None = None
    revision: Readable | None = None
    elsewhere: tuple[Readable, ...] | None = None
    requests: Readable | None = None
    loops: Readable | None = None
    web_research: Readable | None = None
    personal_memory: Readable | None = None
    personal_memory_notes: tuple[Readable, ...] | None = None
    profile_origins: tuple[Readable, ...] | None = None
    note_sources: tuple[Readable, ...] | None = None
    member_summary: Readable | None = None
    model: str | None = None
    effort: str | None = None
    provider: str | None = None
    model_provider: str | None = None
    claude_chat_model: str | None = None
    claude_spend_guard: bool | None = None


def _ids(values) -> list[str]:
    return [str(v) for v in values or () if v is not None and str(v).isdigit()]


def _members(provenance) -> set[SourceRef]:
    return {SourceRef("member", str(item["user_id"])) for item in provenance or ()}


def _origin(origin: Any) -> ConversationId | None:
    """Where a note or summary says it was said, parsed once for the audience, the channel ref and the floor. Anything
    that isn't a conversation id is the unknown case."""
    try:
        return ConversationId(origin) if isinstance(origin, str) else None
    except ValueError:
        return None


def _channel_audience(audience_of: Callable[[ChannelId], Audience | None], conversation: ConversationId) -> Audience:
    """What the channel's readers are now, from what is already known (E-4a's `audience_of`: sync, never fetches).
    A channel it can't resolve gets the narrowest audience, which allows only that same restricted channel."""
    return audience_of(conversation.channel_id) or Audience.channel(conversation, everyone_can_read=False)


def _discord_user(user: str) -> UserId | None:
    """The route takes any string as a user id; an audience needs a Discord one. A string that isn't one has none."""
    try:
        return UserId(user)
    except ValueError:
        return None


def _note_audience(note: dict, origin: ConversationId | None, user: UserId | None, audience: Audience, audience_of) -> Audience:
    """The note's own audience; the origin decides before the user id does (D-024). A conversation note takes the
    selection's. A profile note said in a public channel gets that channel's audience now, not as saved, whoever the user
    is, and reaches nowhere unless everyone can read that channel now (the runtime's `said_to_everyone`, D-028). One
    moved in by the member's Share (origin `private:`) is theirs to share. An unknown origin stays the member's
    own. Where there's no typed Discord user to bind that to, the note can't be labelled and reaches nowhere."""
    if note.get("scope") != "server":
        return audience
    if origin is not None and not origin.private:
        said = _channel_audience(audience_of, origin)
        return said if said.everyone_can_read else Audience.nowhere()
    if user is None:
        return Audience.nowhere()
    return Audience.shared(user) if origin is not None else Audience.own(user)


def _summary_audience(origins, audience: Audience, audience_of) -> Audience:
    """The runtime shows a summary only while every origin is a public channel everyone in the server can read, so this
    is the selection's audience then, and `nowhere()` otherwise: a private or unparseable origin, or any channel that
    isn't everyone-readable (`audience_of` answers that for a channel of another guild too). No origins keep the
    selection's, as the runtime's `all()` over an empty list does."""
    for origin in origins:
        if origin is None or origin.private or not _channel_audience(audience_of, origin).everyone_can_read:
            return Audience.nowhere()
    return audience


def split_context(response: dict, body, audience: Audience, audience_of):
    """`(slot, value, sources, audience)` for every part, in the response's order. A slot is `(field, index)`, the
    index `None` for a part that is one `Readable`. Pure, except that it calls `audience_of`, which is synchronous and
    answers from what is known, so it must run on the loop.

    Every part carries the floor (D-021): the speaker's `member`, `server_memory` for the guild, and a
    `conversation_memory` for each conversation its rows came from. Ids from the response only add to it.
    A selection that moved since the caller computed `audience` raises `Stale` (D-021)."""
    guild, user = str(body.guild_id), str(body.user_id)  # the route's own strings
    speaker = _discord_user(user)
    conversation = ConversationId(body.conversation_id)
    if not conversation.private and audience_of(conversation.channel_id) != audience:  # None counts as a difference
        raise Stale(frozenset({SourceRef("channel", conversation.channel_id)}))
    me, memory = SourceRef("member", user), SourceRef("server_memory", guild)
    here = SourceRef("channel", conversation.channel_id)
    chat = SourceRef("conversation_memory", str(conversation))
    base = {me, memory, chat}
    out = []

    def one(key, value, sources, audience_=audience):
        out.append(((key, None), value, frozenset(sources), audience_))

    def row(key, index, value, sources, audience_=audience):
        out.append(((key, index), value, frozenset(sources), audience_))

    for key, value in response.items():
        if key == "pending":
            sources = base | {here} | _members((value or {}).get("provenance"))
            asked = ((value or {}).get("source") or {}).get("id")
            one(key, value, sources | {SourceRef("message", i) for i in _ids([asked])})
        elif key == "facts":
            one(key, value, base, Audience.server())
        elif key in ("revision", "requests"):
            one(key, value, base)
        elif key in ("loops", "web_research"):
            one(key, value, base | {here})
        elif key == "member_summary":
            # shortcut: the summary_generation id is the member's, as clear_summary(user) has only that; the
            # store's counter is per guild and member, so settle the id space with M2's body
            origins = [_origin(o) for o in (value or {}).get("origins") or ()]
            sources = base | {SourceRef("summary_generation", user)}
            for origin in filter(None, origins):
                sources.add(SourceRef("conversation_memory", str(origin)))
                if not origin.private:
                    sources.add(SourceRef("channel", origin.channel_id))
            label = _summary_audience(origins, audience, audience_of)
            one(key, value, sources, label)
        elif key == "turns":
            for i, turn in enumerate(value):
                burst = [(b.get("source") or {}).get("id") for b in turn.get("burst") or ()]
                sources = base | {here} | _members(turn.get("provenance"))
                sources |= {SourceRef("message", m) for m in _ids([(turn.get("source") or {}).get("id"), *burst])}
                if turn.get("answer_id"):
                    sources.add(SourceRef("saved_answer", str(turn["answer_id"])))
                sources |= {SourceRef("summary_generation", str(s["user_id"])) for s in turn.get("summaries") or ()}
                row(key, i, turn, sources)
        elif key == "elsewhere":
            for i, turn in enumerate(value):
                where = ConversationId(turn["conversation_id"])
                sources = {me, memory, SourceRef("conversation_memory", str(where)), SourceRef("channel", where.channel_id)}
                sources |= _members(turn.get("provenance"))
                sources |= {SourceRef("message", m) for m in _ids(turn.get("messages"))}
                # every such row was kept because its channel was readable by everyone: no Share path writes one
                row(key, i, turn, sources, _channel_audience(audience_of, where))
        elif key == "personal_memory":
            notes = value.get("notes", [])
            rest = {k: v for k, v in value.items() if k != "notes"}
            origins = response.get("profile_origins") or [None] * len(notes)
            learned = response.get("note_sources") or [None] * len(notes)
            one(key, rest, base)
            for i, (note, said, ids) in enumerate(zip(notes, origins, learned, strict=True)):
                origin = _origin(said) if note.get("scope") == "server" else None
                sources = {me, memory, SourceRef("conversation_memory", str(origin or conversation))}
                sources |= _members(note.get("provenance")) | {SourceRef("message", m) for m in _ids(ids)}
                if note.get("scope") != "server":
                    sources.add(here)
                elif origin is not None and not origin.private:
                    sources.add(SourceRef("channel", origin.channel_id))
                own = _note_audience(note, origin, speaker, audience, audience_of)
                row("personal_memory_notes", i, note, sources, own)
                if "profile_origins" in response:
                    row("profile_origins", i, said, sources, own)
                if "note_sources" in response:
                    row("note_sources", i, ids, sources, own)
        elif key not in ("profile_origins", "note_sources", *PLAIN):
            raise ValueError(f"/chat/context returned a part the facade doesn't know: {key!r}")
    return out


def rebuild_context(response: dict, slots, readables) -> ContextEvidence:
    """Put the kernel's `Readable`s back into the response's shape. `slots` come from `split_context` on the same response."""
    fields: dict[str, Any] = {k: response[k] for k in PLAIN if k in response}
    fields["keys"] = tuple(response)
    for (field, index), readable in zip(slots, readables, strict=True):
        if index is None:
            fields[field] = readable
        else:
            fields[field] = (*fields.get(field, ()), readable)
    for key in ("turns", "elsewhere", "profile_origins", "note_sources"):
        if key in response:
            fields.setdefault(key, ())  # a part that is present and empty is an empty tuple, never None
    if "personal_memory" in response:
        fields.setdefault("personal_memory_notes", ())
    return ContextEvidence(**fields)
