"""The surface side of every Discord write (D-004): build the typed payload, ask `authorize()` and hand the
effect to the kernel's `send`. Text is a `Fixed` or a `Readable` (a plain str is refused); the read set is
derived from the payload; `Authorized` is built only by the kernel. jpcall is exempt (D-012)."""

import re

from .kernel import policy, sinks
from .kernel.discord_transport import audience_of_target, make_transport
from .kernel.ids import UserId

# `AllowedMentions.none()` as a payload: bools only, so it carries no text.
MENTIONS_OFF = {'everyone': False, 'users': False, 'roles': False, 'replied_user': False}
_client = None


def component_ids():
    """Every registered custom-ID pattern, from today's tables (the kernel can't import them). A test lists
    them with a sample ID each."""
    from .fri_buttons import ENDED
    from .fri_fixes import TELL_ID
    from .fri_memory_panel import COMPONENT as MEMORY
    from .fri_reports import REPORT_ID
    from .fri_requests import REQUEST_COMPONENT
    from .fri_social import COMPONENT as SOCIAL
    from .fri_workspace import POST_ID
    from .reviews import REVIEW_ID
    patterns = [ENDED, TELL_ID.pattern, MEMORY.pattern, REPORT_ID.pattern, REQUEST_COMPONENT.pattern,
                SOCIAL.pattern, POST_ID.pattern, REVIEW_ID.pattern,
                r'fri:home:(?:chat|request|requests|status|forget|memory|settings)']
    return [re.compile(p) for p in patterns]


def install_transport(client):
    """From `Fri.setup_hook`, once: the kernel's Discord transport, and the actor every effect is made for."""
    global _client
    sinks.install(discord_transport=make_transport(client, component_ids()))
    _client = client


async def out(op, target, *, event, audience=None, view=None, delete_after=None, **payload):
    """Send `op` (`message.send`, `message.reply`, `message.edit`, `message.delete`, `reaction.add`) to `target`.

    `event` is the turn's or event's ID (it makes the effect's ID stable for a retry). `audience` is
    `audience_of_target(target)` unless the caller has a narrower one. Returns what the call site used before: the
    message discord.py returned. `Stale` and `Refused` from the kernel propagate; so do discord.py's errors."""
    action = 'discord.'+op
    channel = target if op == 'message.send' else target.channel
    effect = policy.authorize(
        UserId(str(_client.user.id)), action,
        audience or audience_of_target(channel, message=None if op == 'message.send' else target), payload,
        offered=frozenset({action}), effect_id=policy.effect_id(str(event), action, payload),
        handles=(target, *([view] if view is not None else []),
                 *([{'delete_after': delete_after}] if delete_after is not None else [])))
    return (await sinks.send(effect)).result
