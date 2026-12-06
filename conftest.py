"""Every test gets the kernel's Discord transport installed against a bare client, as `Fri.setup_hook` does at
startup, so a notice sent through `discord_out.out` reaches the test's fake channel and message objects."""

from types import SimpleNamespace

import pytest

from fri import discord_out
from fri.kernel import discord_transport as kernel_discord
from fri.kernel import sinks
from fri.state import embed


class NoController:
    """Tests that run Fri.setup_hook stub Fri.api; starting the real controller (a database, two ports) is for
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


@pytest.fixture(autouse=True)
def discord_transport(monkeypatch):
    monkeypatch.setattr(sinks, "_transport", dict.fromkeys(("dispatch", "send", "commit")))
    monkeypatch.setattr(discord_out, "_client", None)
    monkeypatch.setattr(kernel_discord, "_client", None)
    real = discord_out.install_transport

    def install(client):  # a test's Fri may run setup_hook; the production hook installs once
        sinks._transport["send"] = None
        real(client)

    monkeypatch.setattr(discord_out, "install_transport", install)
    monkeypatch.setattr("fri.fri.install_discord", install)
    install(SimpleNamespace(user=SimpleNamespace(id=999_000_001), owner_id=None))
