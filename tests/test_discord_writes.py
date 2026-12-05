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
# Not Discord: the agent's own edit bookkeeping and the waiting-notice wrapper (which sends through `out`).
NOT_DISCORD = {("self.agent", "edit"), ("self.fri.waiting_notices", "send")}
CONTENT = "content-derived; needs a Readable from TurnContext (E-4c)"
NOTICE_TEXT = CONTENT + ": notice_text(str(exc)), and not every exception message that reaches it is a constant"
# (file, function) -> (how many writes, why)
DEFERRED = {
    ("fri.py", "record_turn"): (1, CONTENT + ": the first-memory edit repeats the reply"),
    ("fri_agent.py", "owner_control"): (5, CONTENT + ": the owner's health report, reply-check overview, model "
                                        "list and settings text"),
    ("fri_agent.py", "settings_preview"): (1, CONTENT + ": the settings preview's text"),
    ("fri_agent.py", "unreadable"): (1, NOTICE_TEXT),
    ("fri_agent.py", "receive"): (1, NOTICE_TEXT),
    ("fri_agent.py", "reply_once"): (1, NOTICE_TEXT),
    ("fri_agent.py", "acknowledge"): (1, CONTENT + ": the model-chosen acknowledgment reaction"),
    ("fri_agent.py", "_send_reports"): (1, CONTENT + ": the owner's reports"),
    ("fri_image_share.py", "send_reply"): (4, CONTENT + ": the image share's reply and upload"),
}


def writes(source: str):
    """(function, 'receiver.method') for each call of a Discord write method."""
    found = []

    class Visitor(ast.NodeVisitor):
        stack: list[str] = []

        def visit_FunctionDef(self, node):
            self.stack.append(node.name)
            self.generic_visit(node)
            self.stack.pop()

        visit_AsyncFunctionDef = visit_FunctionDef

        def visit_Call(self, node):
            func = node.func
            if isinstance(func, ast.Attribute) and func.attr in WRITES:
                found.append((self.stack[-1] if self.stack else "-", ast.unparse(func.value), func.attr))
            self.generic_visit(node)

    Visitor().visit(ast.parse(source))
    return found


def test_the_migrated_modules_write_only_through_the_helper_or_a_listed_site():
    left = {}
    for name in MIGRATED:
        for function, receiver, method in writes((SRC / name).read_text()):
            if (receiver, method) not in NOT_DISCORD:
                left[(name, function)] = left.get((name, function), 0) + 1
    assert left == {key: count for key, (count, _) in DEFERRED.items()}


def test_the_checker_catches_a_direct_write_and_ignores_the_helper():
    assert writes("async def f(m):\n    await m.reply('x')\n") == [("f", "m", "reply")]
    assert writes("async def f(m):\n    await out('message.reply', m, event=1)\n") == []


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
