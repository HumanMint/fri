"""The proxy's append-only spend ledger: one JSON line per event, fsync'd before the event takes effect.

A reservation is written before a request is forwarded. A crash leaves reservations with no settlement;
on reload each counts as spent at its reserved amount, so a cap is never exceeded, only under-used.
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass
from pathlib import Path


class LedgerError(Exception):
    """The ledger can't be read or written; the proxy refuses everything until it can."""


@dataclass
class JobTotals:
    spent: int = 0  # settled spend plus open reservations
    requests: int = 0
    cap_refusals: int = 0
    policy_refusals: int = 0  # 1 once a request was refused for what it asked (a tool, a block, a model, a query)
    first_policy: tuple[str, str] | None = None  # (field, code): fixed names, never text from a request
    closed: bool = False


class Ledger:
    def __init__(self, path: Path):
        self.path = path
        self.jobs: dict[str, JobTotals] = {}
        self.months: dict[str, int] = {}
        self._open: dict[int, tuple[str, str, int]] = {}  # reservation id -> job, month, micros
        self._next = 1
        self.broken = False
        try:
            existed = path.exists()
            data = path.read_bytes() if existed else b""
            self._fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
            if not existed:  # the new directory entry must survive a crash too, or a durable reservation is lost with it
                directory = os.open(path.parent, os.O_RDONLY)
                try:
                    os.fsync(directory)
                finally:
                    os.close(directory)
            self._load(data)
        except (OSError, ValueError, KeyError, TypeError) as exc:
            raise LedgerError(f"ledger unreadable: {type(exc).__name__}") from None

    def _load(self, data: bytes) -> None:
        whole = data.rfind(b"\n") + 1
        for line in data[:whole].split(b"\n"):
            if line:
                self._apply(json.loads(line))  # a bad line before the end fails closed
        if whole < len(data):  # a tail with no newline was never fsync'd, so never forwarded: cut it off
            os.ftruncate(self._fd, whole)

    def _apply(self, e: dict) -> None:
        job = self.jobs.setdefault(e["job"], JobTotals())
        kind = e["ev"]
        if kind == "reserve":
            self._open[e["id"]] = (e["job"], e["month"], e["micros"])
            job.spent += e["micros"]
            job.requests += 1
            self.months[e["month"]] = self.months.get(e["month"], 0) + e["micros"]
            self._next = max(self._next, e["id"] + 1)
        elif kind == "settle":
            _, month, reserved = self._open.pop(e["id"])
            job.spent += e["micros"] - reserved
            self.months[month] += e["micros"] - reserved
        elif kind == "cap":
            job.cap_refusals += 1
        elif kind == "policy":
            job.policy_refusals += 1
            job.first_policy = (e["field"], e["code"])
        elif kind == "close":
            job.closed = True
        else:
            raise ValueError(kind)

    def _write(self, event: dict) -> None:
        if self.broken:
            raise LedgerError("ledger broken")
        try:
            line = memoryview(json.dumps(event, sort_keys=True, separators=(",", ":")).encode() + b"\n")
            while line:  # a short write is finished, never left as a torn line in the middle of the file
                written = os.write(self._fd, line)
                if written <= 0:
                    raise OSError("no progress")
                line = line[written:]
            os.fsync(self._fd)
        except OSError as exc:
            self.broken = True
            raise LedgerError(f"ledger write failed: {type(exc).__name__}") from None
        self._apply(event)

    def totals(self, job: str) -> JobTotals:
        return self.jobs.get(job) or JobTotals()

    def reserve(self, job: str, month: str, micros: int, at: int) -> int:
        rid = self._next
        self._write({"ev": "reserve", "id": rid, "job": job, "month": month, "micros": micros, "at": at})
        return rid

    def settle(self, rid: int, micros: int, at: int) -> None:
        job = self._open[rid][0]
        self._write({"ev": "settle", "id": rid, "job": job, "micros": micros, "at": at})

    def refuse_cap(self, job: str, at: int) -> None:
        self._write({"ev": "cap", "job": job, "at": at})

    def refuse_policy(self, job: str, field: str, code: str, at: int) -> None:
        if not self.totals(job).policy_refusals:  # the first is what the wrapper acts on; the job takes no more requests
            self._write({"ev": "policy", "job": job, "field": field, "code": code, "at": at})

    def close(self, job: str, at: int) -> None:
        self._write({"ev": "close", "job": job, "at": at})
