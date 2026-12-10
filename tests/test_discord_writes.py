"""Every Discord write in the migrated modules goes through `discord_out.out`, except the content-derived sites
listed here (E-4c empties the list)."""

import ast
import asyncio
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import discord
import pytest

from fri import discord_out
from fri.kernel import policy, sinks
from fri.kernel.evidence import Fixed

SRC = Path(__file__).resolve().parents[1] / "src" / "fri"
MIGRATED = ("fri.py", "fri_agent.py", "fri_image_share.py", "fri_notices.py")
WRITES = {"send", "reply", "edit", "delete", "add_reaction", "remove_reaction", "pin", "unpin",
          "create_thread", "change_presence"}
# Not Discord: the agent's own edit bookkeeping, the waiting-notice wrapper (which sends through `out`) and the
# reply text of a turn's result (a string, not a method).
NOT_DISCORD = {("self.agent", "edit"), ("self.fri.waiting_notices", "send"), ("result", "reply")}
CONTENT = "content-derived; needs a Readable from TurnContext (E-4c)"
NOTICE_TEXT = CONTENT + ": notice_text(str(exc)), and not every exception message that reaches it is a constant"
# (file, function, the write as `ast.unparse` prints it) -> why. A replacement write has a different text, so it
# can't inherit a listed one's exemption.
DEFERRED = {
    ("fri.py", "record_turn", "sent.edit(content=content)"):
        CONTENT + ": the first-memory edit repeats the reply",
    ("fri_agent.py", "owner_control", "message.reply(report, allowed_mentions=NO_MENTIONS, suppress_embeds=True)"):
        CONTENT + ": the owner's health report",
    ("fri_agent.py", "owner_control",
     "message.reply(describe(overview), allowed_mentions=NO_MENTIONS, suppress_embeds=True)"):
        CONTENT + ": the owner's reply-check overview",
    ("fri_agent.py", "owner_control",
     "message.reply('available subscription models: ' + ', '.join(catalog) + '. selected models were kept.', "
     "allowed_mentions=NO_MENTIONS)"): CONTENT + ": the owner's model list",
    ("fri_agent.py", "owner_control", "message.reply(text[:1950], file=attachment, allowed_mentions=NO_MENTIONS)"):
        CONTENT + ": the owner's settings text, as a file",
    ("fri_agent.py", "owner_control", "message.reply(text[:1950], allowed_mentions=NO_MENTIONS)"):
        CONTENT + ": the owner's settings text",
    ("fri_agent.py", "settings_preview",
     "message.reply(view.content, view=view, allowed_mentions=NO_MENTIONS, suppress_embeds=True)"):
        CONTENT + ": the settings preview's text",
    ("fri_agent.py", "unreadable",
     "message.reply(notice_text(str(exc))[:1800], allowed_mentions=NO_MENTIONS, mention_author=False)"): NOTICE_TEXT,
    ("fri_agent.py", "receive",
     "message.reply(notice_text(str(exc)), allowed_mentions=NO_MENTIONS, mention_author=False)"): NOTICE_TEXT,
    ("fri_agent.py", "reply_once",
     "message.reply(notice_text(str(exc))[:1800], allowed_mentions=NO_MENTIONS, mention_author=False)"): NOTICE_TEXT,
    ("fri_agent.py", "acknowledge", "current.add_reaction(emoji)"):
        CONTENT + ": the model-chosen acknowledgment reaction",
    ("fri_agent.py", "_send_reports",
     "channel.send(content, view=view, allowed_mentions=NO_MENTIONS, suppress_embeds=True)"):
        CONTENT + ": the owner's reports",
    ("fri_image_share.py", "send_reply", "message.reply(result.reply[:1950], **kwargs)"):
        CONTENT + ": the image share's reply",
    ("fri_image_share.py", "send_reply",
     "message.reply('i checked this one, but can’t attach it here. ' + attribution, **kwargs)"):
        CONTENT + ": the image share's no-attachment reply",
    ("fri_image_share.py", "send_reply", "message.reply(content, file=file, **kwargs)"):
        CONTENT + ": the image share's upload",
    ("fri_image_share.py", "send_reply", "message.reply('discord rejected the image upload. ' + attribution, **kwargs)"):
        CONTENT + ": the image share's rejection notice",
}


def writes(source: str):
    """(function, receiver, method, text) for each Discord write method call, and for each load of one that isn't
    called on the spot (`reply = message.reply`, `run(message.reply)`): an alias or a passed method is a write too."""
    found = []

    class Visitor(ast.NodeVisitor):
        stack: list[str] = []
        called: set[int] = set()  # attribute nodes already counted as their call

        def visit_FunctionDef(self, node):
            self.stack.append(node.name)
            self.generic_visit(node)
            self.stack.pop()

        visit_AsyncFunctionDef = visit_FunctionDef

        def note(self, node, func):
            found.append((self.stack[-1] if self.stack else "-", ast.unparse(func.value), func.attr, ast.unparse(node)))

        def visit_Call(self, node):
            if isinstance(node.func, ast.Attribute) and node.func.attr in WRITES:
                self.called.add(id(node.func))
                self.note(node, node.func)
            self.generic_visit(node)

        def visit_Attribute(self, node):
            if node.attr in WRITES and isinstance(node.ctx, ast.Load) and id(node) not in self.called:
                self.note(node, node)
            self.generic_visit(node)

    Visitor().visit(ast.parse(source))
    return found


def test_the_migrated_modules_write_only_through_the_helper_or_a_listed_site():
    left = {}
    for name in MIGRATED:
        for function, receiver, method, text in writes((SRC / name).read_text()):
            if (receiver, method) not in NOT_DISCORD:
                left[(name, function, text)] = True
    assert set(left) == set(DEFERRED)


def test_the_checker_catches_a_direct_write_and_ignores_the_helper():
    assert writes("async def f(m):\n    await m.reply('x')\n") == [("f", "m", "reply", "m.reply('x')")]
    assert writes("async def f(m):\n    await out('message.reply', m, event=1)\n") == []


def test_the_checker_catches_an_aliased_or_passed_write():
    assert writes("async def f(m):\n    reply = m.reply\n    await reply('x')\n") == [("f", "m", "reply", "m.reply")]
    assert writes("async def f(m):\n    await go(m.edit)\n    await m.send(1)\n") == [
        ("f", "m", "edit", "m.edit"), ("f", "m", "send", "m.send(1)")]


def test_a_replacement_write_does_not_inherit_a_listed_ones_exemption():
    listed = next(iter(DEFERRED))
    assert listed[2] not in [text for *_, text in writes("async def record_turn(sent):\n    await sent.edit(content=other)\n")]


def test_startup_installs_the_transport_once():
    tree = ast.parse((SRC / "fri.py").read_text())
    calls = [n for n in ast.walk(tree) if isinstance(n, ast.Call) and getattr(n.func, "id", "") == "install_discord"]
    assert len(calls) == 1
    with pytest.raises(RuntimeError, match="already installed"):  # the fixture installed it, as startup does
        sinks.install(discord_transport=lambda *a: None)


def test_a_plain_str_leaf_through_the_helper_is_refused():
    channel = Mock(spec=discord.DMChannel, id=5, guild=None, recipient=SimpleNamespace(id=7))
    message = Mock(spec=discord.Message, channel=channel, id=1)
    message.reply = AsyncMock()
    with pytest.raises(TypeError):
        asyncio.run(discord_out.out("message.reply", message, event=1, content="a plain string"))
    message.reply.assert_not_awaited()
    asyncio.run(discord_out.out("message.reply", message, event=1, content=Fixed("fixed")))
    message.reply.assert_awaited_once_with("fixed")


def test_no_authorize_bypass_in_the_helper():
    source = (SRC / "discord_out.py").read_text()
    assert "Authorized(" not in source and "Readable(" not in source
    assert policy.authorize.__module__ == "fri.kernel.policy"
