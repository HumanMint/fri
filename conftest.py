import shutil

import pytest

from fri import fri_own_trouble
from fri.state import embed
from fri.state.store import Store


class NoController:
    """Tests that run Fri.setup_hook stub Fri.api; starting the real controller (a database, two ports) is for
    tests/test_state_embedded.py, which imports the real class itself."""
    @classmethod
    async def start(cls, env=None):
        return cls()

    async def stop(self):
        pass


@pytest.fixture(autouse=True)
def no_embedded_controller(monkeypatch):
    monkeypatch.setattr(embed, 'Controller', NoController)


@pytest.fixture(autouse=True)
def no_earlier_trouble(monkeypatch):
    """Fri counts its own failures per process; one test's must not reach the next."""
    monkeypatch.setattr(fri_own_trouble, 'SEEN', {})
    monkeypatch.setattr(fri_own_trouble, 'TOLD', {})


def copying(create, new_directory):
    """A Store.__init__ that runs `create` for the first new store and copies that one for the later ones."""
    ready = new_directory() / 'ready.sqlite3'

    def start(self, path, worker=True):
        if path.exists():
            return create(self, path, worker)
        if not ready.exists():
            making = new_directory() / 'making.sqlite3'  # Only a finished store gets the name that is copied.
            create(Store.__new__(Store), making)
            making.rename(ready)
        path.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy(ready, path)  # With its mode, 0600.
        self.path, self.worker, self.compared = path, worker, None
    return start


@pytest.fixture(scope='session', autouse=True)
def new_stores_are_copies(tmp_path_factory):
    """Creating every table takes about 57 ms and always gives the same file (tests/test_store_copies.py), so a new
    store starts as a copy of one made once. A store whose file exists still runs the real start."""
    create = Store.__init__
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(Store, '__init__', copying(create, lambda: tmp_path_factory.mktemp('store')))
        yield create
