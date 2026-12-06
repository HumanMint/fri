import threading

import pytest

from fri.kernel import discord_transport, epochs, sinks


@pytest.fixture(autouse=True)
def source(monkeypatch):
    """Fresh epochs owned by the test's thread, and no sinks installed."""
    source = epochs.MemoryEpochs()
    monkeypatch.setattr(epochs, "_source", source)
    monkeypatch.setattr(epochs, "_thread", threading.get_ident())
    monkeypatch.setattr(sinks, "_transport", dict.fromkeys(("dispatch", "send", "commit")))
    monkeypatch.setattr(sinks, "on_commit", [])
    monkeypatch.setattr(sinks, "on_commit_errors", [])
    return source


@pytest.fixture(autouse=True)
def fresh_discord_state(monkeypatch):
    """No client installed and no remembered DM or thread bindings from another test."""
    monkeypatch.setattr(discord_transport, "_client", None)
    monkeypatch.setattr(discord_transport, "_dm_members", {}, raising=False)
    monkeypatch.setattr(discord_transport, "_thread_parents", {}, raising=False)
    monkeypatch.setattr(discord_transport, "_thread_guilds", {}, raising=False)
