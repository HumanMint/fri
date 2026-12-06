"""Round-2 corrections for fri #462 (E-4a): one failing-first test per review item (see the PR body)."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import discord
import pytest
from discord_fakes import GUILD, OWNER, FakeChannel, message
from test_discord_r1 import FRI_ID, Cache, gateway_dm_message
from test_discord_transport import OPEN, run, transport

from fri import discord_out, fri_scope
from fri import fri as runtime
from fri.fri_agent import Agent
from fri.kernel import discord_transport as dt
from fri.kernel.audience import Audience
from fri.kernel.evidence import Fixed
from fri.kernel.ids import ConversationId, UserId
from fri.kernel.policy import Refused


def state_with(guild_data=None):
    state = discord.state.ConnectionState(
        dispatch=lambda *a: None, handlers={}, hooks={}, http=Mock(), intents=discord.Intents.default())
    state.user = discord.ClientUser(state=state, data={
        "id": str(FRI_ID), "username": "fri", "discriminator": "0", "avatar": None, "bot": True, "global_name": None})
    if guild_data:
        state._add_guild(discord.Guild(state=state, data=guild_data))
    return state


GUILD_DATA = {"id": "1", "name": "g", "channels": [], "threads": [], "members": [],
              "roles": [{"id": "1", "name": "@everyone", "permissions": "0", "position": 0, "color": 0,
                         "hoist": False, "managed": False, "mentionable": False}]}


def gateway_guild_message(author_id, channel_id=10, message_id=100):
    """A guild message as the gateway builds it when the channel isn't cached: its channel is a `PartialMessageable`."""
    seen = []
    state = state_with(GUILD_DATA)
    state.dispatch = lambda event, *args: seen.append(args)
    state.parse_message_create({
        "id": str(message_id), "channel_id": str(channel_id), "guild_id": "1", "content": "show reply checks",
        "attachments": [], "embeds": [], "pinned": False, "mention_everyone": False, "tts": False, "type": 0,
        "edited_timestamp": None, "timestamp": "2026-12-05T00:00:00+00:00", "mentions": [], "mention_roles": [],
        "flags": 0, "author": {"id": str(author_id), "username": "robin", "discriminator": "0", "avatar": None,
                               "global_name": None}})
    return seen[0][0]


@pytest.fixture
def out_ready(monkeypatch):
    client = Cache(owner_id=OWNER)
    transport(client)
    monkeypatch.setattr(discord_out, "_client", client)
    return client


# ---- 1: a DM's member from the incoming message ----------------------------------------------


@pytest.fixture
def bot(monkeypatch, tmp_path):
    monkeypatch.setattr(runtime.os, "environ", {
        "GENE_GUILD_ID": "1", "GENE_OWNER_ID": "10", "GENE_WORKSHOP_CHANNEL_ID": "3",
        "GENE_FRI_TOKEN": "synthetic-token", "FRI_DATA": str(tmp_path / "data"),
        "FRI_CHATGPT_AUTH": str(tmp_path / "unused-auth.json")})
    subject = runtime.Fri()
    subject.api = AsyncMock(return_value={"first_memory": True})
    return subject


def test_r2_item01_the_first_memory_notice_reaches_a_fresh_gateway_dm(out_ready, bot):
    incoming = gateway_dm_message(7)
    dt.note_incoming(incoming)  # on_message's first statement
    sent = gateway_dm_message(FRI_ID, message_id=101)  # Fri's own reply, on another recipient-less channel object
    sent.content = "x" * 1990  # no room left: the notice goes out on its own
    result = SimpleNamespace(turn={"reply": "x", "user_id": "7", "conversation_id": "private:50"})
    with patch.object(discord.Message, "reply", AsyncMock(return_value="notice sent")) as reply:
        run(bot.record_turn(result, sent, still=AsyncMock(return_value=True)))
    reply.assert_awaited_once()


def test_r2_item01_a_cold_dm_fetch_reaches_the_fetch_once_the_incoming_message_is_noted(out_ready):
    incoming = gateway_dm_message(7)
    target = gateway_dm_message(7, message_id=99)
    with patch.object(discord.DMChannel, "fetch_message", AsyncMock(return_value=target)) as fetch:
        with pytest.raises(Refused):
            run(dt.fetch_message(incoming.channel, 99))
        fetch.assert_not_awaited()
        dt.note_incoming(incoming)
        got = run(dt.fetch_message(incoming.channel, 99))
    assert got is not None and got.audience == Audience.dm(UserId("7"), ConversationId("private:50"))


def test_r2_item01_a_message_authored_by_fri_binds_nothing(out_ready):
    dt.note_incoming(gateway_dm_message(FRI_ID))
    assert dt._dm_members == {}


# ---- 2: a gateway PartialMessageable ---------------------------------------------------------


def a_reply_checks_request(channel_cache=()):
    got = gateway_guild_message(OWNER)
    assert isinstance(got.channel, discord.PartialMessageable) and got.guild is not None
    agent = SimpleNamespace(fri=SimpleNamespace(owner_id=OWNER, guild_id=1))
    return agent, got


def test_r2_item02_an_uncached_gateway_channel_still_gets_the_migrated_owner_reply(out_ready):
    agent, got = a_reply_checks_request()
    with patch.object(discord.Message, "reply", AsyncMock(return_value="replied")) as reply:
        assert run(Agent.owner_control(agent, got, "show reply checks")) is True
    assert reply.await_args.args == ("dm me for that one.",)


def test_r2_item02_the_cached_channels_audience_answers_for_its_partial_handle(out_ready):
    got = gateway_guild_message(OWNER)
    out_ready.cached[10] = FakeChannel(10, deny=True)
    assert dt.audience_of_target(got.channel) == Audience.channel(ConversationId("public:10"), everyone_can_read=False)
    out_ready.cached[10] = FakeChannel(10)
    assert dt.audience_of_target(got.channel) == OPEN
    with patch.object(discord.Message, "reply", AsyncMock(return_value="replied")):
        assert run(discord_out.out("message.reply", got, event=1, content=Fixed("dm me for that one."))) == "replied"


def test_r2_item02_an_unresolved_guild_handle_is_conversation_only_and_a_member_stays_refused(out_ready):
    got = gateway_guild_message(OWNER)
    assert dt.audience_of_target(got.channel) == Audience.channel(
        ConversationId("public:10"), everyone_can_read=False)
    with pytest.raises(Refused):
        dt.audience_of_target(Mock(spec=discord.Member, id=7, guild=GUILD))


def test_r2_item02_a_partial_dm_handle_is_a_dm_through_its_bound_member(out_ready):
    handle = discord.PartialMessageable(state_with(), 50, type=discord.ChannelType.private)
    with pytest.raises(Refused):
        dt.audience_of_target(handle)
    dt.note_incoming(gateway_dm_message(7))
    assert dt.audience_of_target(handle) == Audience.dm(UserId("7"), ConversationId("private:50"))


# ---- 3: remembered threads in the other two scope handlers -----------------------------------


class Parent(FakeChannel):
    def __init__(self, guild, **k):
        super().__init__(10, **k)
        self.guild = guild

    def permissions_for(self, who):
        return discord.Permissions(view_channel=self.view, read_message_history=True)


def an_archived_thread_under_a_parent():
    """Evidence was read from the thread, then discord.py's parser dropped it from the cache by archiving it."""
    state = state_with(GUILD_DATA)
    guild = state._get_guild(1)

    def payload(archived):
        return {"id": "30", "guild_id": "1", "parent_id": "10", "owner_id": "7", "name": "side", "type": 11,
                "member_count": 1, "message_count": 0, "rate_limit_per_user": 0,
                "thread_metadata": {"archived": archived, "auto_archive_duration": 60, "locked": False,
                                    "archive_timestamp": "2026-12-05T00:00:00+00:00"}}

    parent = Parent(guild)
    guild._channels[10] = parent
    side = discord.Thread(guild=guild, state=state, data=payload(False))
    guild._add_thread(side)
    dt.cached_message(message(side))
    state.parse_thread_update(payload(True))
    assert list(guild.threads) == []
    return guild, parent


def told_by(monkeypatch):
    told = []

    async def notify(channel_id):
        told.append(channel_id)

    monkeypatch.setattr(fri_scope, "notify", notify)
    return told


def test_r2_item03_a_default_role_narrowing_tells_an_archived_thread(monkeypatch):
    guild, parent = an_archived_thread_under_a_parent()
    told = told_by(monkeypatch)
    parent.restrict()
    default = lambda p: SimpleNamespace(permissions=p, is_default=lambda: True, guild=guild)  # noqa: E731
    run(fri_scope.role_updated(default(discord.Permissions.none()), default(discord.Permissions(view_channel=True))))
    assert told == [10, 30]


def test_r2_item03_a_guild_removal_tells_an_archived_thread(monkeypatch):
    guild, _ = an_archived_thread_under_a_parent()
    told = told_by(monkeypatch)
    run(fri_scope.guild_removed(guild))
    assert told == [10, 30]


# ---- round 3 (narrow): A's K3 and Sol r3's two holds ------------------------------------------


def test_r3_k3_a_guildless_partial_that_is_not_a_dm_is_refused_and_binds_nothing(out_ready):
    handle = discord.PartialMessageable(state_with(), 555)  # what `get_partial_messageable(id)` builds for any channel
    with pytest.raises(Refused):
        dt.audience_of_target(handle, message=gateway_dm_message(7, channel_id=555))
    assert 555 not in dt._dm_members


def gateway_webhook_dm_message(app_id, channel_id=50, message_id=102):
    """An application's webhook response in a DM, as discord.py 2.7.1's gateway builds it."""
    seen = []
    state = state_with()
    state.dispatch = lambda event, *args: seen.append(args)
    state.parse_message_create({
        "id": str(message_id), "channel_id": str(channel_id), "content": "synthetic", "attachments": [],
        "embeds": [], "pinned": False, "mention_everyone": False, "tts": False, "type": 20, "edited_timestamp": None,
        "timestamp": "2026-12-05T00:00:00+00:00", "mentions": [], "mention_roles": [], "flags": 0,
        "webhook_id": str(app_id), "application_id": str(app_id),
        "author": {"id": str(app_id), "username": "someapp", "discriminator": "0", "avatar": None,
                   "global_name": None, "bot": True}})
    return seen[0][0]


def test_r3_a_webhook_or_bot_author_never_names_a_dms_member(out_ready):
    dt.note_incoming(gateway_dm_message(7))
    dt.note_incoming(gateway_webhook_dm_message(83))
    assert dt.audience_of_target(gateway_dm_message(FRI_ID, message_id=103).channel) == \
        Audience.dm(UserId("7"), ConversationId("private:50"))
    dt._dm_members.clear()
    dt.note_incoming(gateway_webhook_dm_message(83))
    assert 50 not in dt._dm_members


def test_r3_a_guild_removal_tells_an_archived_thread_whose_parent_is_uncached(monkeypatch):
    state = state_with(GUILD_DATA)
    guild = state._get_guild(1)

    def payload(archived):
        return {"id": "30", "guild_id": "1", "parent_id": "10", "owner_id": "7", "name": "side", "type": 11,
                "member_count": 1, "message_count": 0, "rate_limit_per_user": 0,
                "thread_metadata": {"archived": archived, "auto_archive_duration": 60, "locked": False,
                                    "archive_timestamp": "2026-12-05T00:00:00+00:00"}}

    side = discord.Thread(guild=guild, state=state, data=payload(False))
    guild._add_thread(side)
    assert side.parent is None
    dt.cached_message(message(side))
    state.parse_thread_update(payload(True))
    told = told_by(monkeypatch)
    run(fri_scope.guild_removed(guild))
    assert told == [30]


def test_r3_on_message_binds_the_dm_before_anything_else():
    import ast
    import inspect
    import textwrap
    tree = ast.parse(textwrap.dedent(inspect.getsource(runtime.Fri.on_message)))
    first = tree.body[0].body[0]
    assert ast.unparse(first) == "note_incoming(message)"
