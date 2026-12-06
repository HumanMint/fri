import threading

import pytest
from synthetic_store import SyntheticStore

from fri.improve import signals
from fri.kernel import epochs


@pytest.fixture(autouse=True)
def source(monkeypatch):
    """Fresh epochs owned by the test's thread, and no ledger installed."""
    memory = epochs.MemoryEpochs()
    monkeypatch.setattr(epochs, '_source', memory)
    monkeypatch.setattr(epochs, '_thread', threading.get_ident())
    yield memory
    signals.unwire()


class Switches:
    collecting = True
    memory = True

    async def memory_on(self, user):
        return self.memory


@pytest.fixture
def store():
    return SyntheticStore()


@pytest.fixture
def switches():
    return Switches()


@pytest.fixture
def ledger(store, switches):
    signals.wire(store, collecting=lambda: switches.collecting, memory_on=switches.memory_on,
                    tools=frozenset({'read_history', 'web_search'}))
    return store
