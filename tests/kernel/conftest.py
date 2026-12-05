import threading

import pytest

from fri.kernel import epochs, sinks


@pytest.fixture(autouse=True)
def source(monkeypatch):
    """Fresh epochs owned by the test's thread, and no sinks installed."""
    source = epochs.MemoryEpochs()
    monkeypatch.setattr(epochs, "_source", source)
    monkeypatch.setattr(epochs, "_thread", threading.get_ident())
    monkeypatch.setattr(sinks, "_transport", dict.fromkeys(("dispatch", "send", "commit")))
    monkeypatch.setattr(epochs, "_channel_changes", {})
    monkeypatch.setattr(sinks, "on_commit", [])
    monkeypatch.setattr(sinks, "on_commit_errors", [])
    return source
