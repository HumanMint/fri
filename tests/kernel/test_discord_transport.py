import asyncio
import re
import textwrap
from unittest.mock import AsyncMock, Mock

import discord
import pytest
from discord_fakes import E_KEYS, OWNER, FakeChannel, dm

from fri.kernel import discord_transport as dt
from fri.kernel import epochs, evidence, policy, sinks
from fri.kernel.audience import Audience
from fri.kernel.discord_transport import DiscordReceipt, make_transport
from fri.kernel.evidence import Fixed, Readable, ReadSet, SourceRef
from fri.kernel.ids import ConversationId, MessageId, UserId

FRI = UserId("1")
PATTERNS = [r"fri:test:[a-f0-9]{8}", r"fri:home:chat"]
OPEN = Audience.channel(ConversationId("public:10"), everyone_can_read=True)
NONE = {"everyone": False, "users": False, "roles": False, "replied_user": False}
MSG = SourceRef("message", "9")


@pytest.fixture(autouse=True)
def keys(monkeypatch):  # TEMPORARY: until E's key names are in KEY_NAMES (A's keys-only PR)
    monkeypatch.setattr(evidence, "KEY_NAMES", evidence.KEY_NAMES | E_KEYS)


def run(coro):
    return asyncio.run(coro)


def canary(text="CANARY words", audience=OPEN):
    return Readable(text, {MSG}, audience, ReadSet({(MSG, epochs.current(MSG))}))


class Channel(FakeChannel):
    def __init__(self, *a, **k):
        super().__init__(*a, **k)
        self.send = AsyncMock(return_value="sent")
        self.get_partial_message = Mock(side_effect=lambda i: f"partial:{i}")


def a_message(channel=None, **attrs):
    m = Mock(spec=discord.Message)
    m.channel = channel or Channel(10)
    for name in ("reply", "edit", "delete", "add_reaction"):
        setattr(m, name, AsyncMock(return_value=name + " done"))
    for k, v in attrs.items():
        setattr(m, k, v)
    return m


def effect(op, target, payload, audience=OPEN, handles=(), eid="e1"):
    action = "discord." + op
    return policy.authorize(
        FRI, action, audience, payload, offered=frozenset({action}), effect_id=eid,
        handles=(target, *handles),
    )


def transport(client=None, **kw):
    sinks._transport["send"] = None  # a test may install again with other options
    sinks.install(discord_transport=make_transport(client or Mock(owner_id=OWNER), PATTERNS, **kw))


def send(*args, **kwargs):
    return run(sinks.send(effect(*args, **kwargs)))


def test_each_op_makes_todays_call_and_returns_the_result_in_a_receipt():
    transport()
    channel = Channel(10)
    got = send("message.send", channel, {"content": Fixed("hi"), "allowed_mentions": NONE, "mention_author": False})
    assert got == DiscordReceipt("e1", "message.send", "sent")
    call = channel.send.await_args
    assert call.args == ("hi",) and call.kwargs["mention_author"] is False
    assert call.kwargs["allowed_mentions"].to_dict() == discord.AllowedMentions.none().to_dict()
    m = a_message()
    assert send("message.reply", m, {"content": Fixed("dm me for that one."), "allowed_mentions": NONE}).result == "reply done"
    m.reply.assert_awaited_once()
    assert m.reply.await_args.args == ("dm me for that one.",)
    assert send("message.edit", m, {"content": Fixed("fixed")}).result == "edit done"
    m.edit.assert_awaited_once_with(content="fixed")  # an all-Fixed body: today's kwargs, nothing added
    assert send("message.delete", m, {}).result == "delete done"
    m.delete.assert_awaited_once_with()
    assert send("reaction.add", m, {"emoji": Fixed("🔋")}).result == "add_reaction done"
    m.add_reaction.assert_awaited_once_with("🔋")


def test_a_reply_to_and_delete_after_are_passed_as_they_are_today():
    transport()
    channel = Channel(10)
    send("message.send", channel, {"content": Fixed("x"), "reply_to": MessageId("77")}, handles=({"delete_after": 300},))
    assert channel.send.await_args.kwargs == {"reference": "partial:77", "delete_after": 300}


def test_discord_errors_go_through_unchanged():
    transport()
    m = a_message()
    boom = discord.HTTPException(Mock(status=500, reason="x"), "boom")
    m.reply.side_effect = boom
    with pytest.raises(discord.HTTPException) as caught:
        send("message.reply", m, {"content": Fixed("hi")})
    assert caught.value is boom


def test_a_stale_source_stops_the_call_before_the_transport(source):
    transport()
    m = a_message()
    e = effect("message.reply", m, {"content": canary(), "suppress_embeds": True})
    source.bump([MSG])
    with pytest.raises(epochs.Stale):
        run(sinks.send(e))
    m.reply.assert_not_awaited()


def test_a_recheck_that_raises_stops_the_call_before_discord():
    m = a_message()
    boom = epochs.Stale(frozenset())

    def recheck(destination):
        raise boom

    with pytest.raises(epochs.Stale):
        run(make_transport(Mock(owner_id=OWNER), PATTERNS)(effect("message.reply", m, {"content": Fixed("hi")}), recheck))
    m.reply.assert_not_awaited()


def test_the_destination_comes_from_the_handle_not_the_grant():
    transport()
    member = Audience.dm(UserId("7"), ConversationId("private:50"))
    open_channel = a_message(Channel(10))
    with pytest.raises(policy.Refused):  # a grant for a DM, a handle in a channel everyone can read
        send("message.reply", open_channel, {"content": Fixed("hi")}, audience=member)
    open_channel.reply.assert_not_awaited()
    other_dm = a_message(dm(51, 8))
    with pytest.raises(policy.Refused):  # another member's DM
        send("message.reply", other_dm, {"content": Fixed("hi")}, audience=member)
    other_dm.reply.assert_not_awaited()
    right = a_message(dm(50, 7))
    send("message.reply", right, {"content": Fixed("hi")}, audience=member)
    right.reply.assert_awaited_once()
    owners = a_message(dm(52, OWNER))
    send("message.reply", owners, {"content": Fixed("hi")}, audience=Audience.owner(UserId(str(OWNER))))
    owners.reply.assert_awaited_once()


def test_a_widened_channel_is_refused_for_a_grant_made_while_it_was_restricted():
    transport()
    channel = Channel(10, deny=True)
    m = a_message(channel)
    grant = dt.audience_of(channel)
    channel.overwrites = {}  # opened since
    with pytest.raises(policy.Refused):
        send("message.reply", m, {"content": Fixed("hi")}, audience=grant)


# ---- ordering (D-013) --------------------------------------------------------------------


def test_recheck_comes_once_and_before_the_request():
    events = []
    m = a_message()

    async def request(*a, **k):
        events.append("request")

    m.reply = request

    def recheck(destination):
        events.append("recheck")

    run(make_transport(Mock(owner_id=OWNER), PATTERNS)(effect("message.reply", m, {"content": Fixed("hi")}), recheck))
    assert events == ["recheck", "request"]


def test_a_transport_that_never_rechecks_is_a_runtime_error_at_the_sink():
    async def forgetful(effect, recheck):
        return "receipt"

    sinks.install(discord_transport=forgetful)
    with pytest.raises(RuntimeError):
        send("message.reply", a_message(), {"content": Fixed("hi")})


def test_the_transport_has_no_await_before_its_recheck():
    """Only the request is awaited, and after the recheck: nothing can slip between them."""
    import ast
    import inspect

    src = inspect.getsource(dt.make_transport)
    transport_fn = next(n for n in ast.walk(ast.parse(textwrap.dedent(src)))
                        if isinstance(n, ast.AsyncFunctionDef) and n.name == "transport")
    awaits = [n.lineno for n in ast.walk(transport_fn) if isinstance(n, ast.Await)]
    rechecks = [n.lineno for n in ast.walk(transport_fn)
                if isinstance(n, ast.Call) and getattr(n.func, "id", "") == "recheck"]
    assert len(rechecks) == 1 and awaits and min(awaits) > rechecks[0]
    assert len(awaits) == 1  # the one request is the only await


# ---- rendering ---------------------------------------------------------------------------


def a_view(*items):
    view = discord.ui.View()
    for item in items:
        view.add_item(item)
    return view


def test_a_canary_in_a_button_label_and_an_embed_field_reaches_the_hook_and_the_call():
    async def scenario():
        seen = []
        dt.record.append(lambda eff, rendered: seen.append(rendered))
        try:
            transport()
            m = a_message()
            button = discord.ui.Button(label="live label", custom_id="fri:home:chat")
            payload = {
                "content": Fixed("pick"),
                "embeds": [{"title": Fixed("t"), "fields": [{"name": Fixed("n"), "value": canary("EMBED CANARY"), "inline": False}]}],
                "components": [{"custom_id": Fixed("fri:home:chat"), "label": canary("BUTTON CANARY")}],
            }
            await sinks.send(effect("message.reply", m, payload, handles=(a_view(button),)))
        finally:
            dt.record.clear()
        return seen, m, button

    seen, m, button = run(scenario())
    assert button.label == "BUTTON CANARY"  # the payload's, not the live view's
    assert "BUTTON CANARY" in str(seen) and "EMBED CANARY" in str(seen)
    embed = m.reply.await_args.kwargs["embed"]
    assert embed.fields[0].value == "EMBED CANARY" and m.reply.await_args.kwargs["view"].children[0] is button


def test_a_view_item_with_a_visible_field_the_payload_lacks_is_refused():
    async def scenario(item, payload_components):
        transport()
        m = a_message()
        payload = {"content": Fixed("pick"), "components": payload_components}
        with pytest.raises(policy.Refused):
            await sinks.send(effect("message.reply", m, payload, handles=(a_view(item),)))
        m.reply.assert_not_awaited()

    cid = Fixed("fri:home:chat")
    run(scenario(discord.ui.Button(label="x", custom_id="fri:home:chat"), []))
    run(scenario(discord.ui.Button(label="x", custom_id="fri:home:chat"), [{"custom_id": cid}]))
    run(scenario(discord.ui.Button(label="ok", emoji="🔋", custom_id="fri:home:chat"), [{"custom_id": cid, "label": Fixed("ok")}]))
    select = discord.ui.Select(placeholder="p", custom_id="fri:home:chat", options=[discord.SelectOption(label="a")])
    run(scenario(select, [{"custom_id": cid, "placeholder": Fixed("p")}]))  # options missing
    run(scenario(discord.ui.Button(label="x", url="https://example.invalid/"), []))
    run(scenario(discord.ui.Button(label="x", custom_id="fri:home:chat"), [{"custom_id": Fixed("fri:other"), "label": Fixed("x")}]))


def test_a_select_takes_its_placeholder_and_options_from_the_payload():
    async def scenario():
        transport()
        m = a_message()
        select = discord.ui.Select(custom_id="fri:test:0123abcd", options=[discord.SelectOption(label="live")])
        payload = {"content": Fixed("pick"), "components": [{
            "custom_id": Fixed("fri:test:0123abcd"), "placeholder": Fixed("choose"),
            "options": [{"label": canary("OPTION CANARY"), "description": Fixed("d"), "value": Fixed("v1")}]}]}
        await sinks.send(effect("message.reply", m, payload, handles=(a_view(select),)))
        return select

    select = run(scenario())
    assert select.placeholder == "choose" and [(o.label, o.value, o.description) for o in select.options] == [("OPTION CANARY", "v1", "d")]


def test_a_custom_id_must_fully_match_a_registered_pattern_and_is_never_member_text():
    async def scenario(custom_id, payload_id):
        transport()
        m = a_message()
        button = discord.ui.Button(label="x", custom_id=custom_id)
        payload = {"content": Fixed("p"), "components": [{"custom_id": payload_id, "label": Fixed("x")}]}
        return await sinks.send(effect("message.reply", m, payload, handles=(a_view(button),)))

    assert run(scenario("fri:home:chat", Fixed("fri:home:chat"))).result == "reply done"
    for bad in ("fri:home:chat and free text", "x fri:home:chat", "fri:test:0123ABCD", "fri:test:0123abcdef"):
        with pytest.raises(policy.Refused):
            run(scenario(bad, Fixed(bad)))
    with pytest.raises(policy.Refused):  # a custom ID that is a Readable
        run(scenario("fri:home:chat", canary("fri:home:chat")))


def test_the_registered_patterns_match_a_sample_each():
    from fri.discord_out import component_ids

    samples = [
        "fri:request:preview:" + "a" * 32, "fri:request:" + "b" * 32 + ":submit", "fri:behavior:next",
        "fri:memory:open:" + "c" * 32, "fri:memory:open:123", "fri:tell:" + "d" * 12,
        "fri:learning:" + "e" * 32 + ":summary", "fri:learning:" + "e" * 32 + ":12",
        "fri:social:plan:" + "f" * 32 + ":going", "fri:post:" + "1" * 32 + ":send",
        "fri:review:i:a:" + "2" * 12 + ":" + "3" * 40, "fri:home:chat", "fri:home:settings",
    ]
    patterns = component_ids()
    for sample in samples:
        assert any(p.fullmatch(sample) for p in patterns), sample
    for bad in ("fri:home:chat ", "fri:home", "fri:memory:open:xyz", "other:home:chat"):
        assert not any(p.fullmatch(bad) for p in patterns), bad


# ---- previews ----------------------------------------------------------------------------


def reply_kwargs(payload, target=None):
    transport()
    m = target or a_message()
    send("message.reply", m, payload)
    return m.reply.await_args.kwargs


def test_a_body_with_member_text_needs_suppressed_embeds():
    transport()
    m = a_message()
    with pytest.raises(policy.Refused):
        send("message.reply", m, {"content": canary()})
    m.reply.assert_not_awaited()
    assert reply_kwargs({"content": canary(), "suppress_embeds": True})["suppress_embeds"] is True


def test_member_text_in_an_embed_description_goes_out_unsuppressed():
    kwargs = reply_kwargs({"embeds": [{"description": canary()}]})
    assert "suppress_embeds" not in kwargs and kwargs["embed"].description == "CANARY words"


def test_an_all_fixed_body_goes_out_with_todays_kwargs():
    assert reply_kwargs({"content": Fixed("hello"), "allowed_mentions": NONE}).keys() == {"allowed_mentions"}


def test_a_body_of_fixed_text_and_formatted_parts_goes_out_unsuppressed_and_still_goes_stale(source):
    author = SourceRef("member", "7")
    when = Readable(1_700_000_000, {MSG}, OPEN, ReadSet({(MSG, 0)}))
    ref = Readable(UserId("7"), {author}, OPEN, ReadSet({(author, 0)}))
    body = evidence.join(Fixed("due "), evidence.timestamp(when, "R"), Fixed(" "), evidence.mention(ref))
    transport()
    m = a_message()
    e = effect("message.reply", m, {"content": body})
    assert ("content",) not in e.readable_paths  # formatted, not member text
    run(sinks.send(e))
    assert "suppress_embeds" not in m.reply.await_args.kwargs
    assert m.reply.await_args.args == ("due <t:1700000000:R> <@7>",)
    source.bump([author])
    with pytest.raises(epochs.Stale):
        run(sinks.send(e))


def embed_url(url, urls=()):
    transport(receipt_urls=lambda: urls)
    m = a_message()
    return m, send("message.reply", m, {"embeds": [{"title": Fixed("t"), "url": url}]})


def test_an_embed_url_must_be_fixed_or_from_a_receipt():
    m, _ = embed_url(Fixed("https://example.invalid/a"))
    assert m.reply.await_args.kwargs["embed"].url == "https://example.invalid/a"
    with pytest.raises(policy.Refused):
        embed_url(canary("https://example.invalid/free"))
    m, _ = embed_url(canary("https://example.invalid/r"), urls=("https://example.invalid/r",))
    assert m.reply.await_args.kwargs["embed"].url == "https://example.invalid/r"


def test_an_unknown_payload_key_or_mentions_key_is_never_sent():
    transport()
    with pytest.raises(policy.Refused):
        send("message.delete", a_message(), {"content": Fixed("x")})
    with pytest.raises(policy.Refused):
        send("message.reply", a_message(), {"content": Fixed("x"), "allowed_mentions": {"parse": Fixed("everyone")}})


# ---- edits: one test per branch ----------------------------------------------------------


def test_message_edit_with_member_text_sets_suppress():
    transport()
    m = a_message()
    send("message.edit", m, {"content": canary()})
    m.edit.assert_awaited_once_with(content="CANARY words", suppress=True)


class Flagless:
    """An `Interaction.edit_original_response`-style target: no `suppress` argument to set."""

    def __init__(self, flags, channel):
        self.channel, self.edit, self.flags = channel, AsyncMock(return_value="edited"), flags


def test_a_flagless_edit_goes_out_only_when_the_live_target_is_suppressed():
    transport()
    suppressed = Flagless(discord.MessageFlags._from_value(discord.MessageFlags.suppress_embeds.flag), Channel(10))
    send("message.edit", suppressed, {"content": canary()})
    suppressed.edit.assert_awaited_once_with(content="CANARY words")
    open_ = Flagless(discord.MessageFlags._from_value(0), Channel(10))
    with pytest.raises(policy.Refused):
        send("message.edit", open_, {"content": canary()})
    unknown = Flagless(None, Channel(10))  # a PartialMessage or a thinking response
    with pytest.raises(policy.Refused):
        send("message.edit", unknown, {"content": canary()})
    open_.edit.assert_not_awaited()
    unknown.edit.assert_not_awaited()


def test_the_record_hook_sees_only_the_rendered_strings():
    seen = []
    dt.record.append(lambda eff, rendered: seen.append((eff, rendered)))
    try:
        transport(Mock(owner_id=OWNER, http=Mock(token="SECRET-TOKEN")))
        send("message.reply", a_message(), {"content": Fixed("hello")})
    finally:
        dt.record.clear()
    (eff, rendered), = seen
    assert rendered == {"op": "message.reply", "content": "hello", "embeds": [], "components": []}
    assert "SECRET-TOKEN" not in repr(rendered) + repr(eff.payload)


def test_a_plain_str_leaf_is_refused_before_anything_is_sent():
    transport()
    with pytest.raises(TypeError):
        effect("message.reply", a_message(), {"content": "plain"})


def test_the_pattern_list_is_regexes_matched_whole():
    assert re.compile(PATTERNS[0]).fullmatch("fri:test:0123abcd")
