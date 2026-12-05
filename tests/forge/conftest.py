import json
import sys
import time
from pathlib import Path

import pytest
from forge_fakes import BEARER, KEY, SECRET, TRUNK, Core, Upstream, make_trunk

from fri_forge import shortcuts
from fri_forge.client import JobClient
from fri_forge.job import ForgeConfig
from fri_forge.ledger import Ledger
from fri_forge.proxy import Proxy, ProxyConfig, Upstreams

STANDIN = Path(__file__).with_name("standin_cli.py")


class World:
    """An upstream, a job API, a trunk and a proxy between them, all on loopback."""

    def __init__(self, tmp: Path, files=None, monthly_cap=100_000_000, models=None):
        self.tmp = tmp
        self.git_root = tmp / "git"
        self.sha = make_trunk(self.git_root, files or TRUNK)
        self.upstream = Upstream(self.git_root, forbidden=[BEARER])
        self.core = Core([])
        self.ledger_path = tmp / "ledger.jsonl"
        self.ledger = Ledger(self.ledger_path)
        kwargs = {"models": models} if models else {}
        self.cfg = ProxyConfig(
            secret=SECRET, api_key=KEY, prices=shortcuts.PRICES, monthly_cap_micros=monthly_cap,
            upstream=Upstreams(anthropic=self.upstream.server.url + "/a", github=self.upstream.server.url + "/g",
                               core=self.core.server.url), upstream_timeout=2, **kwargs)
        from forge_fakes import Server
        self.server = Server(Proxy(self.cfg, self.ledger).app())
        self.url = self.server.url

    def queue(self, job: dict) -> dict:
        self.upstream.forbidden.append(job["proxy_token"])
        self.core.jobs.append(job)
        return job

    def forge(self, script: dict, **overrides) -> tuple[JobClient, ForgeConfig]:
        path = self.tmp / f"script-{len(list(self.tmp.glob('script-*')))}.json"
        path.write_text(json.dumps(script))
        client = JobClient(self.url + "/core", BEARER, "forge/test")
        cfg = ForgeConfig(
            self.tmp / "work", self.url, lambda job, stage, attempt: [sys.executable, str(STANDIN), str(path)],
            shortcuts.has_credentials, shortcuts.clean, shortcuts.check_spec, secrets=(BEARER,),
            check_timeout=120, heartbeat_every=5)
        for key, value in overrides.items():
            object.__setattr__(cfg, key, value)
        return client, cfg

    def stop(self):
        for server in (self.server, self.core.server, self.upstream.server):
            server.stop()


@pytest.fixture
def world(tmp_path):
    made = []

    def make(**kwargs):
        made.append(World(tmp_path, **kwargs))
        return made[-1]

    yield make
    for item in made:
        item.stop()
        # The upstream fails the test if it ever saw a job token, the bearer, or a model request without the key.
        assert item.upstream.violations == []


def now() -> int:
    return int(time.time())
