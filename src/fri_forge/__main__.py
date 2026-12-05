"""`python -m fri_forge forge|proxy`: wires the shortcuts and the environment into the two processes.

The forge reads its bearer from its environment and nothing else secret. The proxy reads the coding key
and the HMAC secret from files, never prints them, and logs no body, header, key or token.
"""

from __future__ import annotations

import logging
import os
import sys
from pathlib import Path
from typing import Mapping

from aiohttp import web

from . import shortcuts
from .client import Job, JobClient
from .job import ForgeConfig, serve
from .ledger import Ledger
from .proxy import Proxy, ProxyConfig, Upstreams

MODELS = {"feature": "claude-sonnet-5-5", "skill_eval": "claude-sonnet-5-5", "repair": "claude-opus-5-5"}


def claude_command(job: Job, stage: str, attempt: int) -> list[str]:
    """The Claude Code CLI, reading its prompt on stdin: file tools only, no shell, bounded turns."""
    tools = "Read,Edit,Write,Glob,Grep"
    return ["claude", "-p", "--output-format", "text", "--model", MODELS[job.kind], "--max-turns", "60",
            "--tools", tools, "--allowedTools", tools, "--permission-mode", "dontAsk"]


def read_secret(path: str) -> str:
    return Path(path).read_text().strip()


def forge_config(env: Mapping[str, str]) -> tuple[JobClient, ForgeConfig]:
    bearer = env["FORGE_BEARER"]
    deny = tuple(name.strip() for name in Path(env["FORGE_DENY_NAMES_FILE"]).read_text().splitlines()
                 if name.strip()) if env.get("FORGE_DENY_NAMES_FILE") else ()
    uid = int(env["FORGE_AGENT_UID"]) if env.get("FORGE_AGENT_UID") else None
    if hasattr(os, "geteuid") and os.geteuid() == 0 and not uid:
        raise SystemExit("refusing to run as root without FORGE_AGENT_UID: the agent and the checks need their own uid")
    client = JobClient(env["FORGE_CORE_URL"], bearer, env.get("FORGE_VERSION", "forge/1"))
    return client, ForgeConfig(
        Path(env.get("FORGE_WORK_DIR", "/work")), env["FORGE_PROXY_URL"], claude_command,
        shortcuts.has_credentials, shortcuts.clean, shortcuts.check_spec,
        deny, (bearer,), agent_uid=uid)


def proxy_app(env: Mapping[str, str]) -> web.Application:
    cfg = ProxyConfig(
        secret=read_secret(env["PROXY_SECRET_FILE"]).encode(), api_key=read_secret(env["PROXY_KEY_FILE"]),
        prices=shortcuts.PRICES, monthly_cap_micros=int(env["PROXY_MONTHLY_CAP_MICROS"]),
        upstream=Upstreams(core=env.get("PROXY_CORE_URL")))
    return Proxy(cfg, Ledger(Path(env["PROXY_LEDGER"]))).app()


def main(argv: list[str] | None = None, env: Mapping[str, str] | None = None) -> int:
    argv, env = sys.argv[1:] if argv is None else argv, os.environ if env is None else env
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s")
    if argv == ["forge"]:
        client, cfg = forge_config(env)
        serve(client, cfg)
    elif argv == ["proxy"]:
        web.run_app(proxy_app(env), host=env.get("PROXY_HOST", "0.0.0.0"),
                    port=int(env.get("PROXY_PORT", "8080")), access_log=None)
    else:
        print("usage: python -m fri_forge forge|proxy", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
