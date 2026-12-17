"""Explicit invitations only; no ambient chat collection or timed eavesdropping."""

import re

import discord

from .fri_context import addressed_content


def visible_content(content):
    # Mirror the controller's deterministic invitation gate, including unfinished quotes/code.
    visible = re.sub(r'(?ms)^[ \t]*>>>.*\Z', '', content)
    visible = re.sub(r'(?m)^[ \t]*>[^\n]*', '', visible)
    visible = re.sub(r'(?s)(`{3,}|~{3,}).*?(?:\1|\Z)', '', visible)
    visible = re.sub(r'(?s)(`+).*?(?:\1|\Z)', '', visible)
    visible = re.sub(r'(?i)https?://\S+', '', visible)
    return re.sub(r'"[^"\n]*"|“[^”\n]*”|(?<!\w)\'[^\'\n]*\'', '', visible)


def named(content):
    """Fri's name as a word in what Discord shows: not quoted, in code or a URL, and not "Friday", a day range
    ("mon-fri") or a day ("this fri")."""
    return bool(re.search(r'(?<![\w@/#])(?<!\w-)(?<!\bthis\s)(?<!\bnext\s)(?<!\blast\s)fri(?!\w|-\w)',
                          ' '.join(visible_content(content or '').split()), re.IGNORECASE))


def explicit_mention(message, bot_id):
    mentions = getattr(message, 'mentions', ())
    return bool(bot_id and isinstance(mentions, (list, tuple)) and bot_id in {user.id for user in mentions} and
                re.search(r'(?<!\\)<@!?'+re.escape(str(bot_id))+r'>', visible_content(message.content or '')))


def pinged(message, bot_id):
    """Discord shows this as pinging Fri: a mention, a reply ping, or Fri's own integration role."""
    users, roles = getattr(message, 'mentions', ()), getattr(message, 'role_mentions', ())
    return bool(bot_id and (
        (isinstance(users, (list, tuple)) and any(getattr(u, 'id', None) == bot_id for u in users)) or
        (isinstance(roles, (list, tuple)) and
         any(getattr(getattr(r, 'tags', None), 'bot_id', None) == bot_id for r in roles))))


async def addressed_text(message, bot_id, calls=()):
    """`calls`: a phone call's own posts (jpcall). A reply to one is to the call, whose requester answers with its
    buttons, so it isn't said to chat Fri; Fri's name or a mention still is. Callers pass none for a privacy control
    (see Agent.call_posts)."""
    content = message.content or ''
    explicit = explicit_mention(message, bot_id)
    # Quoted messages, code, URLs and Friday should not wake Fri by accident.
    name = named(content)
    reference = getattr(message, 'reference', None)
    responding = False
    if not explicit and not name and reference and reference.message_id and reference.message_id not in calls:
        original = reference.resolved
        if original is None:
            try:
                original = await message.channel.fetch_message(reference.message_id)
            except discord.HTTPException:
                return None
        responding = getattr(getattr(original, 'author', None), 'id', None) == bot_id
    if not (explicit or name or responding):
        return None
    return addressed_content(content, bot_id) or 'hey'
