"""Every test gets the kernel's Discord transport installed against a bare client, as `Fri.setup_hook` does at
startup, so a notice sent through `discord_out.out` reaches the test's fake channel and message objects."""

from types import SimpleNamespace

import pytest

from fri import discord_out
from fri.kernel import evidence, sinks

# TEMPORARY, until A's keys-only PR puts E's Discord key names in `kernel.keys.KEY_NAMES`; delete with it.
E_KEYS = frozenset(
    "content embeds components reply_to allowed_mentions mention_author suppress_embeds suppress emoji "
    "channel_id message_id title description url color timestamp fields name value inline footer text "
    "icon_url author image thumbnail type custom_id label style placeholder options default min_values "
    "max_values disabled parse users roles everyone replied_user".split()
)


@pytest.fixture(autouse=True)
def discord_transport(monkeypatch, request):
    if not request.path.name.startswith("test_kernel_"):  # A's tests check the key list itself
        monkeypatch.setattr(evidence, "KEY_NAMES", evidence.KEY_NAMES | E_KEYS)
    monkeypatch.setattr(sinks, "_transport", dict.fromkeys(("dispatch", "send", "commit")))
    monkeypatch.setattr(discord_out, "_client", None)
    real = discord_out.install

    def install(client):  # a test's Fri may run setup_hook; the production hook installs once
        sinks._transport["send"] = None
        real(client)

    monkeypatch.setattr(discord_out, "install", install)
    monkeypatch.setattr("fri.fri.install_discord", install)
    install(SimpleNamespace(user=SimpleNamespace(id=999_000_001), owner_id=None))
