import asyncio
from types import SimpleNamespace

import pytest
from discord_fakes import FakeChannel, message

from fri.kernel import discord_transport as dt
from fri.kernel import epochs, policy, sinks
from fri.kernel.audience import Audience
from fri.kernel.evidence import SourceRef
from fri.kernel.ids import ConversationId, UserId

U7 = UserId("7")
AUTHOR, MSG, CHAN = SourceRef("member", "7"), SourceRef("message", "100"), SourceRef("channel", "10")
OPEN = Audience.channel(ConversationId("public:10"), everyone_can_read=True)
RESTRICTED = Audience.channel(ConversationId("public:10"), everyone_can_read=False)


class History:
    """The channel as `fetch_message` and a history read see it, with a hook that runs in the first await."""

    def __init__(self, channel, *messages, before=None):
        self.channel, self.messages, self.before = channel, messages, before

    def __getattr__(self, name):
        return getattr(self.channel, name)

    @property
    def __class__(self):  # it stands in for the channel it wraps
        return self.channel.__class__

    async def fetch_message(self, message_id):
        await asyncio.sleep(0)
        if self.before:
            self.before()
            self.before = None
        return next(m for m in self.messages if m.id == message_id)

    async def read(self):
        await asyncio.sleep(0)
        if self.before:
            self.before()
            self.before = None
        return self.messages


def run(coro):
    return asyncio.run(coro)


def test_a_cached_message_carries_message_author_and_channel_sources():
    channel = FakeChannel(10)
    got = dt.cached_message(message(channel, content="hello there"))
    assert got.value == "hello there" and got.audience == OPEN
    assert got.sources == {AUTHOR, MSG, CHAN}


def test_the_text_fri_reads_includes_cards_attachment_names_and_forwards():
    import discord

    embed = discord.Embed(title="card title", description="card body")
    embed.add_field(name="f", value="v")
    snapshot = SimpleNamespace(content="forwarded words", embeds=[])
    m = message(
        FakeChannel(10),
        content="hi",
        embeds=[embed],
        attachments=[SimpleNamespace(filename="cat.png")],
    )
    m.message_snapshots = [snapshot]
    assert dt.message_text(m).split("\n") == [
        "hi", "card title", "card body", "f", "v", "cat.png", "forwarded words",
    ]


def test_a_fetch_wraps_the_message_with_three_sources():
    channel = FakeChannel(10)
    got = run(dt.fetch_message(History(channel, message(channel)), 100))
    assert got.sources == {AUTHOR, MSG, CHAN} and got.audience == OPEN


def test_a_channel_restricted_before_the_fence_yields_the_restricted_audience():
    channel = FakeChannel(10)
    wrapped = dt.fetch_message(History(channel, message(channel)), 100)
    channel.restrict()  # after the caller's call, before the kernel's fence
    assert run(wrapped).audience == RESTRICTED


def test_a_channel_scope_change_during_a_fetch_is_absent_not_retried(source):
    channel = FakeChannel(10)
    calls = []

    def narrows():
        calls.append(1)
        channel.restrict()
        source.bump([CHAN])  # the listener's channel_scope_changed

    history = History(channel, message(channel), before=narrows)
    assert run(dt.fetch_message(history, 100)) is None and calls == [1]


def test_an_edit_during_a_fetch_is_read_again(source):
    channel = FakeChannel(10)
    history = History(channel, message(channel), before=lambda: source.bump([MSG]))
    assert run(dt.fetch_message(history, 100)).sources == {AUTHOR, MSG, CHAN}


def test_a_moved_author_during_a_fetch_is_absent(source):
    channel = FakeChannel(10)
    history = History(channel, message(channel), before=lambda: source.bump([AUTHOR]))
    assert run(dt.fetch_message(history, 100)) is None


def test_an_empty_scan_after_a_channel_scope_change_is_absent(source):
    channel = FakeChannel(10)
    history = History(channel, before=lambda: source.bump([CHAN]))
    assert run(dt.scan_messages(history, history.read)) is None


def test_a_scan_wraps_each_message_and_holds_back_one_before_its_authors_cutoff():
    channel = FakeChannel(10)
    old, new = message(channel, 100, author=7), message(channel, 200, author=8)
    cutoff = {"100"}  # the erase cutoff of author 7 covers message 100
    history = History(channel, old, new)
    got = run(dt.scan_messages(channel, history.read, held_back=lambda mid, uid: mid in cutoff))
    assert [r.sources for r in got] == [
        {SourceRef("member", "8"), SourceRef("message", "200"), CHAN}
    ]
    got = run(dt.fetch_message(history, 100, held_back=lambda mid, uid: mid in cutoff))
    assert got is None  # absent, not an error


def send_effect(evidence):
    return policy.authorize(
        UserId("1"), "discord.message.send", RESTRICTED, {"content": evidence},
        offered=frozenset({"discord.message.send"}), effect_id="e",
    )


def installed():
    async def transport(effect, recheck):
        recheck(effect.audience)
        return "receipt"

    sinks.install(discord_transport=transport)


def test_a_forget_me_after_the_read_makes_the_payload_refused_at_the_sink(source):
    channel = FakeChannel(10)
    installed()
    evidence = dt.cached_message(message(channel))
    effect = policy.authorize(
        UserId("1"), "discord.message.send", OPEN, {"content": evidence},
        offered=frozenset({"discord.message.send"}), effect_id="e",
    )
    source.bump([AUTHOR])  # erase_member
    with pytest.raises(epochs.Stale):
        run(sinks.send(effect))


def test_a_channel_scope_change_does_the_same(source):
    channel = FakeChannel(10)
    installed()
    evidence = dt.cached_message(message(channel))
    effect = policy.authorize(
        UserId("1"), "discord.message.send", OPEN, {"content": evidence},
        offered=frozenset({"discord.message.send"}), effect_id="e",
    )
    source.bump([CHAN])
    with pytest.raises(epochs.Stale):
        run(sinks.send(effect))


def test_a_member_name_is_server_readable_with_the_member_source():
    got = dt.member_name(SimpleNamespace(id=7, display_name="Robin"))
    assert got.value == "Robin" and got.audience == Audience.server()
    assert got.sources == {AUTHOR} and (AUTHOR, 0) in got.read_set.pairs


def test_a_channel_name_has_the_channels_audience():
    got = dt.channel_name(FakeChannel(10, name="staff", deny=True))
    assert got.sources == {CHAN} and got.audience == RESTRICTED


def test_a_role_name_has_no_source_and_the_server_audience():
    got = dt.role_name(SimpleNamespace(name="regulars"))
    assert got.sources == frozenset() and got.audience == Audience.server()


def test_a_restricted_channels_name_is_refused_in_an_open_channels_payload():
    name = dt.channel_name(FakeChannel(11, name="staff", deny=True))
    with pytest.raises(policy.Refused):
        policy.authorize(
            UserId("1"), "discord.message.send", OPEN,
            {"content": name}, offered=frozenset({"discord.message.send"}), effect_id="e",
        )
    ok = dt.channel_name(FakeChannel(12, name="lounge"))
    policy.authorize(
        UserId("1"), "discord.message.send", OPEN, {"content": ok},
        offered=frozenset({"discord.message.send"}), effect_id="e",
    )
