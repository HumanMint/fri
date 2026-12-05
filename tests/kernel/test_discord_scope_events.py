import asyncio
from types import SimpleNamespace
from unittest.mock import Mock

import discord
import pytest
from discord_fakes import GUILD, FakeChannel

from fri import fri_scope
from fri.fri import Fri
from fri.kernel.evidence import SourceRef

DENY = discord.PermissionOverwrite(view_channel=False)


@pytest.fixture
def told(monkeypatch):
    seen = []

    async def notify(channel_id):
        seen.append(channel_id)

    monkeypatch.setattr(fri_scope, "notify", notify)
    monkeypatch.setattr(GUILD, "threads", [], raising=False)
    monkeypatch.setattr(GUILD, "channels", [], raising=False)
    return seen


def thread_of(parent, thread_id):
    return SimpleNamespace(id=thread_id, parent_id=parent.id)


def copy_of(channel, **changes):
    after = FakeChannel(channel.id, nsfw=channel.nsfw, name=channel.name)
    after.overwrites = dict(channel.overwrites)
    for key, value in changes.items():
        setattr(after, key, value)
    return after


def test_a_new_overwrite_tells_the_channel_and_its_threads(told):
    before = FakeChannel(10)
    GUILD.threads = [thread_of(before, 30), thread_of(FakeChannel(11), 31)]
    asyncio.run(fri_scope.channel_updated(before, copy_of(before, overwrites={"role": DENY})))
    assert told == [10, 30]


def test_the_age_restricted_flag_tells_it(told):
    before = FakeChannel(10)
    asyncio.run(fri_scope.channel_updated(before, copy_of(before, nsfw=True)))
    assert told == [10]


def test_opening_a_channel_tells_it_too(told):
    before = FakeChannel(10, deny=True)
    asyncio.run(fri_scope.channel_updated(before, copy_of(before, overwrites={})))
    assert told == [10]


def test_a_topic_edit_or_rename_tells_nothing(told):
    before = FakeChannel(10)
    asyncio.run(fri_scope.channel_updated(before, copy_of(before, name="renamed")))
    assert told == []


def category(channel_id, children, overwrites=()):
    cat = Mock(spec=discord.CategoryChannel, id=channel_id, guild=GUILD)
    cat.overwrites, cat.channels = dict(overwrites), children
    return cat


def test_a_categorys_overwrite_change_tells_every_channel_and_thread_in_it(told):
    kids = [FakeChannel(10), FakeChannel(11)]
    GUILD.threads = [thread_of(kids[0], 30)]
    asyncio.run(fri_scope.channel_updated(category(5, kids), category(5, kids, {"role": DENY})))
    assert told == [5, 10, 30, 11]


def test_a_category_rename_tells_nothing(told):
    kids = [FakeChannel(10)]
    asyncio.run(fri_scope.channel_updated(category(5, kids), category(5, kids)))
    assert told == []


def role(permissions, default=True, guild=GUILD):
    return SimpleNamespace(
        permissions=permissions, is_default=lambda: default, guild=guild
    )


def test_the_default_roles_permission_change_tells_the_channels_not_readable_by_everyone(told):
    GUILD.channels = [FakeChannel(10), FakeChannel(11, deny=True), category(5, [])]
    GUILD.threads = [thread_of(GUILD.channels[1], 31)]
    asyncio.run(fri_scope.role_updated(role(discord.Permissions.none()), role(discord.Permissions(view_channel=True))))
    assert told == [11, 5, 31]  # its thread is restricted with it; the open channel isn't told, the category is


def test_another_role_or_an_unchanged_default_role_tells_nothing(told):
    GUILD.channels, GUILD.threads = [FakeChannel(11, deny=True)], []
    same = discord.Permissions(view_channel=True)
    asyncio.run(fri_scope.role_updated(role(same), role(same)))
    asyncio.run(fri_scope.role_updated(role(same), role(discord.Permissions.none(), default=False)))
    assert told == []


def test_a_deleted_channel_a_deleted_thread_and_a_removed_guild(told):
    gone = FakeChannel(10)
    GUILD.threads = [thread_of(gone, 30)]
    asyncio.run(fri_scope.channel_removed(gone))
    asyncio.run(fri_scope.thread_removed(31))
    GUILD.channels, GUILD.threads = [FakeChannel(20), FakeChannel(21)], [thread_of(FakeChannel(20), 40)]
    asyncio.run(fri_scope.guild_removed(GUILD))
    assert told == [10, 30, 31, 20, 21, 40]


def test_the_listeners_move_the_epoch_as_their_first_await(source, monkeypatch):
    """Started and stepped once, each listener has already moved the channel's epoch (the kernel's entry never
    suspends), so nothing in flight reads the old scope."""
    monkeypatch.setattr(GUILD, "threads", [], raising=False)
    monkeypatch.setattr(GUILD, "channels", [], raising=False)
    bot = SimpleNamespace(agent=None)
    for listener, args, channel in (
        (Fri.on_guild_channel_delete, (FakeChannel(10),), "10"),
        (Fri.on_raw_thread_delete, (SimpleNamespace(guild_id=1, thread_id=31),), "31"),
        (Fri.on_guild_remove, (SimpleNamespace(channels=[FakeChannel(20)], threads=[]),), "20"),
        (Fri.on_guild_channel_update, (FakeChannel(12), FakeChannel(12, nsfw=True)), "12"),
    ):
        ref = SourceRef("channel", channel)
        coro = listener(bot, *args)
        try:
            coro.send(None)
        except StopIteration:
            pass
        assert source.current(ref) == 1, listener.__name__
