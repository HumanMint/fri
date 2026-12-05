import json
import subprocess
import sys
import time
from pathlib import Path

import httpx
import pytest
from forge_fakes import BEARER, KEY, SECRET, TRUNK, Core, Server, Upstream, make_trunk

from fri_forge import shortcuts
from fri_forge.client import JobClient
from fri_forge.job import ForgeConfig
from fri_forge.ledger import Ledger
from fri_forge.proxy import Proxy, ProxyConfig, Upstreams

STANDIN = Path(__file__).with_name("standin_cli.py")


class World:
    """An upstream (model API, git host and fri-core's job API on one app) and a proxy in front of it."""

    def __init__(self, tmp: Path, files=None, monthly_cap=100_000_000, models=None, tcp=False, **proxy_options):
        self.tmp = tmp
        self.git_root = tmp / "git"
        self.sha = make_trunk(self.git_root, files or TRUNK)
        self.core = Core([])
        self.upstream = Upstream(self.git_root, forbidden=[BEARER], core=self.core, tcp=tcp)
        self.ledger_path = tmp / "ledger.jsonl"
        self.ledger = Ledger(self.ledger_path)
        up = self.upstream.server.url
        kwargs = {"models": models} if models else {}
        kwargs.update(proxy_options)
        self.cfg = ProxyConfig(
            secret=SECRET, api_key=KEY, prices=shortcuts.PRICES, monthly_cap_micros=monthly_cap,
            upstream=Upstreams(anthropic=up + "/a", github=up + "/g", core=up), upstream_timeout=2, **kwargs)
        self.server = Server(Proxy(self.cfg, self.ledger, self.upstream.server.connector()).app(), tcp)
        self.proxy_url = self.server.url
        self.http = httpx.Client(base_url=self.proxy_url, transport=self.server.transport(), timeout=10)

    def queue(self, job: dict) -> dict:
        self.upstream.forbidden.append(job["proxy_token"])
        self.core.jobs.append(job)
        return job

    def fetch(self, root: Path, job) -> None:
        """Stands in for the git fetch through the proxy, which needs TCP (see test_real_git_*)."""
        subprocess.run(["git", "fetch", "-q", "--no-tags", str(self.git_root / "HumanMint" / "fri.git"),
                        job.base_sha], cwd=root, check=True, capture_output=True)

    def forge(self, script: dict, **overrides) -> tuple[JobClient, ForgeConfig]:
        path = self.tmp / f"script-{len(list(self.tmp.glob('script-*')))}.json"
        path.write_text(json.dumps(script))
        client = JobClient(self.proxy_url + "/core", BEARER, "forge/test", transport=self.server.transport())
        cfg = ForgeConfig(
            self.tmp / "work", self.proxy_url,
            lambda job, stage, attempt: [sys.executable, str(STANDIN), str(path)],
            shortcuts.has_credentials, shortcuts.clean, shortcuts.check_spec, secrets=(BEARER,),
            check_timeout=120, heartbeat_every=5, transport=self.server.transport(),
            agent_env={"STANDIN_SOCKET": self.server.path or ""}, fetch=None if self.server.tcp else self.fetch)
        for key, value in overrides.items():
            object.__setattr__(cfg, key, value)
        return client, cfg

    def stop(self):
        self.http.close()
        for server in (self.server, self.upstream.server):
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
