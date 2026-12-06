"""Round-1 corrections for fri #462 (E-4a): one failing-first test per review item (see the PR body)."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import discord
import pytest
from discord_fakes import GUILD, OWNER, FakeChannel, dm, message
from test_discord_transport import (
    MSG,
    NONE,
    OPEN,
    Channel,
    a_message,
    a_view,
    canary,
    effect,
    run,
    send,
    transport,
)

from fri import discord_out, fri_scope
from fri.fri_reports import ReportButton
from fri.kernel import discord_transport as dt
from fri.kernel import epochs, evidence, sinks
from fri.kernel.audience import Audience
from fri.kernel.evidence import Fixed, SourceRef
from fri.kernel.ids import ChannelId, ConversationId, UserId
from fri.kernel.policy import Refused

FRI_ID = 1
OWNER_AUDIENCE = Audience.owner(UserId(str(OWNER)))


class Cache:
    """A client whose cache holds some channels."""

    def __init__(self, *channels, owner_id=None):
        self.cached = {c.id: c for c in channels}
        self.owner_id, self.user = owner_id, SimpleNamespace(id=FRI_ID)

    def get_channel(self, channel_id):
        return self.cached.get(channel_id)


# ---- 1: a gateway-built DM -------------------------------------------------------------------


def gateway_dm_message(author_id, channel_id=50, message_id=100):
    """A message in a DM as discord.py 2.7.1's gateway builds it: its `DMChannel` has no recipient."""
    seen = []
    state = discord.state.ConnectionState(
        dispatch=lambda event, *args: seen.append(args), handlers={}, hooks={}, http=Mock(),
        intents=discord.Intents.default())
    state.user = discord.ClientUser(state=state, data={
        "id": str(FRI_ID), "username": "fri", "discriminator": "0", "avatar": None, "bot": True, "global_name": None})
    state.parse_message_create({
        "id": str(message_id), "channel_id": str(channel_id), "content": "synthetic words", "attachments": [],
        "embeds": [], "pinned": False, "mention_everyone": False, "tts": False, "type": 0, "edited_timestamp": None,
        "timestamp": "2026-12-05T00:00:00+00:00", "mentions": [], "mention_roles": [], "flags": 0,
        "author": {"id": str(author_id), "username": "robin", "discriminator": "0", "avatar": None, "global_name": None}})
    return seen[0][0]


@pytest.fixture
def out_ready(monkeypatch):
    client = Cache(owner_id=OWNER)
    transport(client)
    monkeypatch.setattr(discord_out, "_client", client)
    return client


def test_r1_item01_gateway_dm_recharging_reaction(out_ready):
    got = gateway_dm_message(7)
    assert got.channel.recipient is None
    with patch.object(discord.Message, "add_reaction", AsyncMock(return_value="reacted")) as react:
        assert run(discord_out.out("reaction.add", got, event=1, emoji=Fixed("🔋"))) == "reacted"
    react.assert_awaited_once_with("🔋")


def test_r1_item01_gateway_dm_fixed_reply(out_ready):
    got = gateway_dm_message(7)
    with patch.object(discord.Message, "reply", AsyncMock(return_value="replied")) as reply:
        assert run(discord_out.out("message.reply", got, event=1, content=Fixed("dm me for that one."))) == "replied"
    reply.assert_awaited_once_with("dm me for that one.")


def test_r1_item01_gateway_dm_waiting_notice_is_sent_then_deleted(out_ready):
    asked, notice = gateway_dm_message(7), gateway_dm_message(FRI_ID, message_id=101)  # Fri's own notice, another channel object
    with patch.object(discord.Message, "reply", AsyncMock(return_value=notice)), \
            patch.object(discord.Message, "delete", AsyncMock(return_value="gone")) as delete:
        sent = run(discord_out.out("message.reply", asked, event=1, content=Fixed("hold on"), delete_after=300))
        assert run(discord_out.out("message.delete", sent, event=sent.id)) == "gone"
    delete.assert_awaited_once_with()


def test_r1_item01_a_dm_with_nobody_known_stays_refused(out_ready):
    own = gateway_dm_message(FRI_ID)  # Fri's own message in a DM nothing has bound yet
    with patch.object(discord.Message, "delete", AsyncMock()) as delete, pytest.raises(Refused):
        run(discord_out.out("message.delete", own, event=1))
    delete.assert_not_awaited()


def test_r1_item01_the_cached_dm_names_the_member(out_ready):
    out_ready.cached[50] = dm(50, 7)
    own = gateway_dm_message(FRI_ID)
    assert dt.audience_of_target(own.channel, message=own) == Audience.dm(UserId("7"), ConversationId("private:50"))


def test_r1_item01_the_owners_gateway_dm_is_the_owner_audience(out_ready):
    got = gateway_dm_message(OWNER, channel_id=51)
    assert dt.audience_of_target(got.channel, message=got) == OWNER_AUDIENCE
    with patch.object(discord.Message, "reply", AsyncMock(return_value="replied")):
        assert run(discord_out.out("message.reply", got, event=1, content=Fixed("hi"))) == "replied"


# ---- 2: one audience, from the cache ---------------------------------------------------------


def test_r1_item02_a_detached_restricted_handle_sends_when_the_cache_says_open():
    transport(Cache(FakeChannel(10)))
    detached = Channel(10, deny=True)
    assert send("message.send", detached, {"content": Fixed("hi")}, audience=OPEN).result == "sent"


def test_r1_item02_a_detached_open_handle_is_refused_when_the_cache_says_restricted():
    transport(Cache(FakeChannel(10, deny=True)))
    detached = Channel(10)
    with pytest.raises(Refused):
        send("message.send", detached, {"content": Fixed("hi")}, audience=OPEN)
    detached.send.assert_not_awaited()


def test_r1_item02_cached_message_takes_the_caches_audience(monkeypatch):
    restricted = Audience.channel(ConversationId("public:10"), everyone_can_read=False)
    monkeypatch.setattr(dt, "_client", Cache(FakeChannel(10, deny=True)))
    assert dt.cached_message(message(FakeChannel(10))).audience == restricted
    monkeypatch.setattr(dt, "_client", Cache(FakeChannel(10)))
    assert dt.cached_message(message(FakeChannel(10, deny=True))).audience == OPEN


def test_r1_item02_the_owners_dm_is_the_owner_audience_everywhere(monkeypatch):
    monkeypatch.setattr(dt, "_client", Cache(dm(51, OWNER), owner_id=OWNER))
    assert dt.audience_of(ChannelId("51")) == OWNER_AUDIENCE
    assert dt.audience_of_target(dm(51, OWNER)) == OWNER_AUDIENCE
    assert dt.cached_message(message(dm(51, OWNER))).audience == OWNER_AUDIENCE
    assert dt.channel_name(FakeChannel(10)).audience == OPEN


# ---- 3: K2, only channels --------------------------------------------------------------------


def test_r1_item03_a_member_target_is_refused_before_any_call():
    transport()
    made_up = Audience.channel(ConversationId("public:7"), everyone_can_read=False)
    member = Mock(spec=discord.Member, id=7, guild=GUILD)
    member.send = AsyncMock()
    with pytest.raises(Refused):
        send("message.send", member, {"content": Fixed("hi")}, audience=made_up)
    member.send.assert_not_awaited()
    guessed = SimpleNamespace(id=7, guild=GUILD, send=AsyncMock())  # a fake that only has a `guild`
    with pytest.raises(Refused):
        send("message.send", guessed, {"content": Fixed("hi")}, audience=made_up)
    guessed.send.assert_not_awaited()
    user = Mock(spec=discord.User, id=7)
    user.send = AsyncMock()
    with pytest.raises(Refused):
        send("message.send", user, {"content": Fixed("hi")}, audience=made_up)
    user.send.assert_not_awaited()


# ---- 4: read results are checked -------------------------------------------------------------


class Returns(FakeChannel):
    """A channel whose fetch returns whatever the test says."""

    def __init__(self, result, *a, **k):
        super().__init__(*a, **k)
        self.result = result

    async def fetch_message(self, message_id):
        return self.result


def test_r1_item04_a_fetch_that_returns_another_message_or_channel_is_absent():
    other = FakeChannel(11)
    assert run(dt.fetch_message(Returns(message(FakeChannel(10), 101), 10), 100)) is None
    assert run(dt.fetch_message(Returns(message(other, 100), 10), 100)) is None
    assert run(dt.fetch_message(Returns(None, 10), 100)) is None
    assert run(dt.fetch_message(Returns(message(FakeChannel(10), 100), 10), 100)).value == "synthetic words"


def test_r1_item04_a_scan_drops_a_row_from_another_channel_and_none_is_absent():
    channel, other = FakeChannel(10), FakeChannel(11)

    async def rows():
        return [message(other, 100, author=8, content="PRIVATE"), message(channel, 200, author=7)]

    got = run(dt.scan_messages(channel, rows))
    assert [r.value for r in got] == ["synthetic words"]

    async def none():
        return None

    assert run(dt.scan_messages(channel, none)) is None


# ---- 5: the erase cutoff on cached reads -----------------------------------------------------


def test_r1_item05_a_cached_message_at_its_authors_cutoff_is_not_wrapped():
    channel = FakeChannel(10)
    assert dt.cached_message(message(channel), held_back=lambda mid, uid: mid == "100") is None
    assert dt.cached_message(message(channel), held_back=lambda mid, uid: False).value == "synthetic words"


# ---- 6: scope events -------------------------------------------------------------------------


DENY = discord.PermissionOverwrite(view_channel=False)


def a_category(channel_id, children, overwrites=()):
    cat = Mock(spec=discord.CategoryChannel, id=channel_id, guild=GUILD)
    cat.overwrites, cat.channels, cat.is_nsfw = dict(overwrites), children, lambda: False
    cat.permissions_for = lambda who: discord.Permissions(view_channel=False, read_message_history=True)
    return cat


def test_r1_item06_a_categorys_own_epoch_moves_on_both_narrowings(source, monkeypatch):
    monkeypatch.setattr(GUILD, "threads", [], raising=False)
    kids = [FakeChannel(10)]
    monkeypatch.setattr(GUILD, "channels", [a_category(5, kids)], raising=False)
    ref = SourceRef("channel", "5")
    run(fri_scope.channel_updated(a_category(5, kids), a_category(5, kids, {"role": DENY})))
    assert source.current(ref) == 1  # its own overwrites
    default = lambda p: SimpleNamespace(permissions=p, is_default=lambda: True, guild=GUILD)  # noqa: E731
    run(fri_scope.role_updated(default(discord.Permissions.none()), default(discord.Permissions(view_channel=True))))
    assert source.current(ref) == 2  # the default role


def test_r1_item06_a_thread_that_left_the_cache_is_told_when_its_parent_narrows(monkeypatch):
    state = discord.state.ConnectionState(
        dispatch=lambda *a: None, handlers={}, hooks={}, http=Mock(), intents=discord.Intents.default())
    guild = discord.Guild(state=state, data={
        "id": "1", "name": "g", "channels": [], "threads": [], "members": [],
        "roles": [{"id": "1", "name": "@everyone", "permissions": "0", "position": 0, "color": 0, "hoist": False,
                   "managed": False, "mentionable": False}]})
    state._add_guild(guild)

    def payload(archived):
        return {"id": "30", "guild_id": "1", "parent_id": "10", "owner_id": "7", "name": "side", "type": 11,
                "member_count": 1, "message_count": 0, "rate_limit_per_user": 0,
                "thread_metadata": {"archived": archived, "auto_archive_duration": 60, "locked": False,
                                    "archive_timestamp": "2026-12-05T00:00:00+00:00"}}

    class Parent(FakeChannel):
        def __init__(self, **k):
            super().__init__(10, **k)
            self.guild = guild

        def permissions_for(self, who):
            return discord.Permissions(view_channel=self.view, read_message_history=True)

    parent = Parent()
    guild._channels[10] = parent
    side = discord.Thread(guild=guild, state=state, data=payload(False))
    guild._add_thread(side)
    dt.cached_message(message(side))  # evidence from the thread: its parent is recorded
    state.parse_thread_update(payload(True))  # archived: discord.py drops it from the cache
    assert list(guild.threads) == []
    told = []

    async def notify(channel_id):
        told.append(channel_id)

    monkeypatch.setattr(fri_scope, "notify", notify)
    closed = Parent()
    closed.restrict()
    run(fri_scope.channel_updated(parent, closed))
    assert told == [10, 30]


# ---- 7: hooks before the final check, hooks get inert data -----------------------------------


def test_r1_item07_a_hook_that_moves_a_source_stops_the_request(source):
    dt.record.append(lambda meta, rendered: source.bump([MSG]))
    try:
        transport()
        m = a_message()
        e = effect("message.reply", m, {"content": canary(), "suppress_embeds": True})
        with pytest.raises(epochs.Stale):
            run(sinks.send(e))
    finally:
        dt.record.clear()
    m.reply.assert_not_awaited()


def test_r1_item07_a_hook_gets_plain_data_never_the_effect_or_a_handle():
    seen = []
    dt.record.append(lambda meta, rendered: seen.append((meta, rendered)))
    try:
        transport()
        send("message.reply", a_message(), {"content": Fixed("hello")}, handles=({"delete_after": 5},))
    finally:
        dt.record.clear()
    (meta, rendered), = seen
    assert meta == {"effect_id": "e1", "action": "discord.message.reply", "audience": OPEN}
    assert rendered["content"] == "hello"
    assert not isinstance(meta, evidence.Authorized) and "handles" not in repr(meta)


# ---- 8: handles carry no visible text --------------------------------------------------------


def test_r1_item08_a_handle_cannot_change_what_is_sent():
    transport()
    m = a_message()
    for handle in (
        {"content": "SECRET", "allowed_mentions": discord.AllowedMentions.all(), "suppress_embeds": False},
        {"delete_after": True}, {"delete_after": "5"}, {"delete_after": 5, "view": None},
    ):
        with pytest.raises(Refused):
            send("message.reply", m, {"content": Fixed("hi"), "allowed_mentions": NONE}, handles=(handle,))
    m.reply.assert_not_awaited()
    with pytest.raises(Refused):  # no behavior key at all for an edit
        send("message.edit", m, {"content": Fixed("hi")}, handles=({"delete_after": 5},))
    m.edit.assert_not_awaited()
    send("message.reply", m, {"content": Fixed("hi")}, handles=({"delete_after": 2.5},))
    assert m.reply.await_args.kwargs == {"delete_after": 2.5}


REPORT_CUSTOM_ID = "fri:learning:" + "a" * 32 + ":summary"


def test_r1_item08_a_dynamic_items_label_comes_from_the_payload():
    async def scenario(payload_components):
        sinks._transport["send"] = None
        sinks.install(discord_transport=dt.make_transport(Mock(owner_id=OWNER), discord_out.component_ids()))
        m = a_message()
        view = a_view(ReportButton("a" * 32, "summary", label="LIVE LABEL"))
        await sinks.send(effect("message.reply", m, {"content": Fixed("pick"), "components": payload_components},
                                handles=(view,)))
        return m, view

    with pytest.raises(Refused):
        run(scenario([{"custom_id": Fixed(REPORT_CUSTOM_ID)}]))  # the label is not in the payload
    m, view = run(scenario([{"custom_id": Fixed(REPORT_CUSTOM_ID), "label": canary("PAYLOAD LABEL")}]))
    assert view.children[0].item.label == "PAYLOAD LABEL"
    assert view.children[0].to_component_dict()["label"] == "PAYLOAD LABEL"


# ---- 9: body shape and edit previews ---------------------------------------------------------


def test_r1_item09_a_body_that_is_not_one_text_leaf_is_refused():
    transport()
    m = a_message()
    for body in ((canary(),), [Fixed("a"), Fixed("b")], {"key": Fixed("a")}):
        with pytest.raises(Refused):
            send("message.reply", m, {"content": body})
        with pytest.raises(Refused):
            send("message.edit", m, {"content": body})
    m.reply.assert_not_awaited()
    m.edit.assert_not_awaited()


def test_r1_item09_an_embed_only_edit_keeps_the_messages_suppressed_flag():
    transport()
    flags = discord.MessageFlags._from_value
    suppressed = a_message(flags=flags(discord.MessageFlags.suppress_embeds.flag))
    send("message.edit", suppressed, {"embeds": [{"title": Fixed("t")}]})
    assert suppressed.edit.await_args.kwargs["suppress"] is True
    plain = a_message(flags=flags(0))
    send("message.edit", plain, {"embeds": [{"title": Fixed("t")}]})
    assert plain.edit.await_args.kwargs["suppress"] is False


# ---- 10: embed URLs --------------------------------------------------------------------------

RECEIPT = "https://example.invalid/r"


SHAPES = {
    "fixed, not a receipt": lambda: [{"url": Fixed("https://example.invalid/fixed")}],
    "a Readable wraps the image": lambda: [{"image": canary({"url": RECEIPT})}],
    "a Readable wraps the embed list": lambda: canary([{"url": RECEIPT}]),
    "a Readable wraps the embed": lambda: [canary({"url": RECEIPT})],
    "fixed prefix and a formatted zone": lambda: [
        {"url": evidence.join(Fixed("https://example.invalid/"), evidence.mention(UserId("7")))}],
}


@pytest.mark.parametrize("shape", SHAPES)
def test_r1_item10_an_embed_url_that_is_not_a_receipt_url_is_refused(shape):
    transport(receipt_urls=lambda: (RECEIPT,))
    m = a_message()
    with pytest.raises(Refused):
        send("message.reply", m, {"embeds": SHAPES[shape]()})
    m.reply.assert_not_awaited()


def test_r1_item10_a_receipt_url_goes_out():
    transport(receipt_urls=lambda: (RECEIPT,))
    m = a_message()
    send("message.reply", m, {"embeds": [{"title": Fixed("t"), "url": canary(RECEIPT), "image": {"url": canary(RECEIPT)}}]})
    assert m.reply.await_args.kwargs["embed"].url == RECEIPT


# ---- 12: card text ---------------------------------------------------------------------------


def test_r1_item12_a_link_cards_site_and_author_are_read():
    card = discord.Embed.from_dict({"type": "link", "title": "card title", "description": "card body",
                                    "provider": {"name": "Example Site"}, "author": {"name": "Some Writer"}})
    got = dt.message_text(message(FakeChannel(10), content="hi", embeds=[card]))
    assert got.split("\n") == ["hi", "Example Site", "Some Writer", "card title", "card body"]
