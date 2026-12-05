"""Fake Discord objects for the transport tests (synthetic ids and names)."""

from types import SimpleNamespace
from unittest.mock import Mock

import discord

EVERYONE = SimpleNamespace(name="@everyone")
GUILD = SimpleNamespace(id=1, default_role=EVERYONE)
OWNER = 900


class FakeChannel:
    """A guild text channel whose readability can change while a test runs."""

    def __init__(self, channel_id=10, *, view=True, history=True, nsfw=False, deny=False, name="lounge"):
        self.id, self.name, self.guild = channel_id, name, GUILD
        self.view, self.history, self.nsfw = view, history, nsfw
        self.overwrites = {"role": discord.PermissionOverwrite(view_channel=False)} if deny else {}

    def is_nsfw(self):
        return self.nsfw

    def permissions_for(self, who):
        return discord.Permissions(
            view_channel=self.view and who is EVERYONE, read_message_history=self.history
        )

    def restrict(self):
        self.overwrites = {"role": discord.PermissionOverwrite(view_channel=False)}


def thread(parent, kind=discord.ChannelType.public_thread, thread_id=30):
    t = Mock(spec=discord.Thread, guild=GUILD, type=kind, id=thread_id, name="side talk")
    t.parent = parent
    return t


def dm(channel_id=50, member=7):
    d = Mock(spec=discord.DMChannel, id=channel_id, recipient=SimpleNamespace(id=member), guild=None)
    return d


def message(channel, message_id=100, author=7, content="synthetic words", embeds=(), attachments=()):
    return SimpleNamespace(
        id=message_id,
        content=content,
        embeds=list(embeds),
        attachments=list(attachments),
        author=SimpleNamespace(id=author),
        channel=channel,
    )


# E's payload keys (brief E-4a); until A's keys-only PR lands the tests add them to the kernel's list.
E_KEYS = frozenset(
    "content embeds components reply_to allowed_mentions mention_author suppress_embeds suppress emoji "
    "channel_id message_id title description url color timestamp fields name value inline footer text "
    "icon_url author image thumbnail type custom_id label style placeholder options default min_values "
    "max_values disabled parse users roles everyone replied_user".split()
)
