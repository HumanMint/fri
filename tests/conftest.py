import pytest

from fri.state import embed


class NoController:
    """Unit tests that run Fri.setup_hook stub Fri.api; starting the real controller (a database, two ports) is for
    tests/test_state_embedded.py, which imports the real class itself."""
    url = 'http://controller.invalid'

    @classmethod
    async def start(cls, env=None):
        return cls()

    async def stop(self):
        pass


@pytest.fixture(autouse=True)
def no_embedded_controller(monkeypatch):
    monkeypatch.setattr(embed, 'Controller', NoController)
