"""The I-10 client: claim, heartbeat, artifact upload and finish, over HTTP with the forge bearer.

fri-core's side of these routes is A's. `base_url` is wherever the routes are reachable (in the compose
fragment, the proxy's `/core` relay).
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Mapping

import httpx

MAX_ARTIFACT = 5 * 1024 * 1024
_JOB_FIELDS = {"id", "lease", "proposal", "repo", "base_sha", "kind", "spec", "allowed_paths",
               "frozen_tests", "caps", "proxy_token"}
_SPEC_FIELDS = {"title", "repro", "acceptance", "notes"}


class JobRejected(ValueError):
    """The server's job isn't shaped as I-10 says; `str()` names a field, never its value."""


@dataclass(frozen=True)
class Job:
    id: str
    lease: str
    proposal: Mapping[str, Any]
    repo: str
    base_sha: str
    kind: str
    spec: Mapping[str, str]
    allowed_paths: tuple[str, ...]
    frozen_tests: tuple[tuple[str, str], ...]  # (path, sha256; "" until the reproduce stage freezes it)
    usd_micros: int
    minutes: int
    attempts: int
    proxy_token: str = ""

    @classmethod
    def parse(cls, raw: Any) -> "Job":
        def need(cond: bool, name: str):
            if not cond:
                raise JobRejected(f"bad job field: {name}")
        need(isinstance(raw, dict) and set(raw) <= _JOB_FIELDS and {"id", "lease", "repo", "base_sha",
             "kind", "spec", "allowed_paths", "caps", "proxy_token"} <= set(raw), "shape")
        need(isinstance(raw["id"], str) and re.fullmatch(r"[0-9a-f]{12}", raw["id"]), "id")
        need(isinstance(raw["lease"], str) and raw["lease"], "lease")
        need(raw["repo"] in ("fri", "gene"), "repo")
        need(isinstance(raw["base_sha"], str) and re.fullmatch(r"[0-9a-f]{40}", raw["base_sha"]), "base_sha")
        need(raw["kind"] in ("feature", "repair", "skill_eval"), "kind")
        spec = raw["spec"]
        need(isinstance(spec, dict) and set(spec) <= _SPEC_FIELDS
             and all(isinstance(v, str) for v in spec.values()), "spec")
        paths = raw["allowed_paths"]
        need(isinstance(paths, list) and paths and all(isinstance(p, str) for p in paths), "allowed_paths")
        frozen = raw.get("frozen_tests") or []
        need(isinstance(frozen, list) and all(
            isinstance(t, dict) and isinstance(t.get("path"), str)
            and isinstance(t.get("sha256", ""), str) for t in frozen), "frozen_tests")
        need(raw["kind"] != "repair" or frozen, "frozen_tests")
        caps = raw["caps"]
        need(isinstance(caps, dict) and all(type(caps.get(k)) is int and caps[k] > 0
                                            for k in ("usd_micros", "minutes", "attempts")), "caps")
        need(isinstance(raw["proxy_token"], str) and raw["proxy_token"], "proxy_token")
        return cls(raw["id"], raw["lease"], raw.get("proposal") or {}, raw["repo"], raw["base_sha"],
                   raw["kind"], spec, tuple(paths), tuple((t["path"], t.get("sha256", "")) for t in frozen),
                   caps["usd_micros"], caps["minutes"], min(caps["attempts"], 5), raw["proxy_token"])

    def __repr__(self) -> str:  # the token never reaches a log through a repr
        return f"Job(id={self.id!r}, repo={self.repo!r}, kind={self.kind!r})"


class JobClient:
    def __init__(self, base_url: str, bearer: str, forge_version: str, *, timeout: float = 30,
                 transport: httpx.BaseTransport | None = None):
        self._http = httpx.Client(base_url=base_url.rstrip("/"), timeout=timeout, transport=transport,
                                  headers={"Authorization": f"Bearer {bearer}"})
        self.version = forge_version

    def close(self) -> None:
        self._http.close()

    def claim(self) -> Job | None:
        reply = self._http.post("/forge/claim", json={"forge": self.version})
        reply.raise_for_status()
        raw = reply.json()
        return None if raw is None else Job.parse(raw)

    def heartbeat(self, job: Job, stage: str) -> bool:
        """True when the owner withdrew the build or the proposal changed: stop."""
        reply = self._http.post(f"/forge/jobs/{job.id}/heartbeat", json={"lease": job.lease, "stage": stage})
        reply.raise_for_status()
        return bool(reply.json().get("cancel"))

    def upload(self, job: Job, bundle: bytes, sha256: str) -> None:
        if len(bundle) > MAX_ARTIFACT:
            raise ValueError("artifact over 5 MB")
        reply = self._http.put(f"/forge/jobs/{job.id}/artifact", content=bundle,
                               headers={"X-Lease": job.lease, "X-Sha256": sha256,
                                        "Content-Type": "application/octet-stream"})
        reply.raise_for_status()

    def finish(self, job: Job, body: Mapping[str, Any]) -> None:
        reply = self._http.post(f"/forge/jobs/{job.id}/finish", json={"lease": job.lease, **body})
        reply.raise_for_status()
