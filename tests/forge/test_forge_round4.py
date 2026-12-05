"""Correction round 4 on fri #450 (Sol's review of 747ed36): each test is the witness for its item."""

import json
import logging
import os
import signal
import stat
import subprocess
import sys
import time
from contextlib import closing
from types import SimpleNamespace

import httpx
import pytest
from forge_fakes import BEARER, job_for
from test_forge_job import SCRIPT, finish_of
from test_forge_proxy import mint, send

from fri_forge import isolation
from fri_forge import token as tokens
from fri_forge.client import Job, JobClient
from fri_forge.job import ProxyHandle, Run, serve
from fri_forge.ledger import Ledger, LedgerError
from fri_forge.proxy import UsageTap

# --- R4-1: the ledger's directory entry is durable ------------------------------------------------------

def test_first_reservation_syncs_the_ledger_directory(tmp_path, monkeypatch):
    synced = []
    real_fsync = os.fsync

    def record_sync(fd):
        synced.append(os.fstat(fd).st_mode)
        real_fsync(fd)

    monkeypatch.setattr(os, "fsync", record_sync)
    ledger = Ledger(tmp_path / "spend.jsonl")
    ledger.reserve("aaaaaaaaaaaa", "2026-12", 6225, 1)

    assert any(stat.S_ISREG(mode) for mode in synced)
    assert any(stat.S_ISDIR(mode) for mode in synced)


# --- R4-3: only valid usage is final -------------------------------------------------------------------

@pytest.mark.parametrize("usage", [
    '{"input_tokens":100,"output_tokens":null}', '{"input_tokens":100,"output_tokens":"5"}',
    '{"input_tokens":100,"output_tokens":true}', '{"input_tokens":100,"output_tokens":-1}',
    '{"input_tokens":null,"output_tokens":5}', '{"output_tokens":5}',
    '{"input_tokens":1,"output_tokens":5,"cache_read_input_tokens":null}'])
def test_provider_usage_without_a_numeric_output_count_is_unconfirmed(usage):
    tap = UsageTap(sse=False)
    tap.feed(b'{"usage":' + usage.encode() + b"}")
    tap.end()
    assert not tap.final


def test_valid_usage_with_cache_counters_is_final():
    tap = UsageTap(sse=False)
    tap.feed(b'{"usage":{"input_tokens":1,"output_tokens":5,"cache_read_input_tokens":7,"service_tier":"x"}}')
    tap.end()
    assert tap.final


def test_a_streamed_null_output_count_is_unconfirmed():
    tap = UsageTap(sse=True)
    tap.feed(b'data: {"type":"message_start","message":{"usage":{"input_tokens":3,"output_tokens":1}}}\n'
             b'data: {"type":"message_delta","usage":{"output_tokens":null}}\n')
    tap.end()
    assert not tap.final


def test_a_response_with_a_null_output_count_settles_at_the_reservation(world):
    w = world()
    w.upstream.usage = (100, None)
    assert send(w, token=mint()).status_code == 200
    totals = w.ledger.totals("aaaaaaaaaaaa")
    reserved = next(json.loads(line)["micros"] for line in w.ledger_path.read_text().splitlines()
                    if json.loads(line)["ev"] == "reserve")
    assert reserved > 0 and totals.spent == reserved


# --- R4-4: a claim read error is temporary --------------------------------------------------------------

def test_claim_retries_response_decoding_error(world):
    w = world()
    fixture_client, cfg = w.forge({})
    fixture_client.close()
    attempts = []

    def claim(request):
        attempts.append(request)
        if len(attempts) == 1:
            raise httpx.DecodingError("compressed response was unreadable")
        return httpx.Response(200, content=b"null")

    transport = httpx.MockTransport(claim)
    with closing(JobClient("http://fake", BEARER, "forge/test", transport=transport)) as client:
        serve(client, cfg, idle=0, once=True)

    assert len(attempts) == 2


def test_a_client_error_other_than_429_still_ends_the_worker(world):
    w = world()
    fixture_client, cfg = w.forge({})
    fixture_client.close()
    transport = httpx.MockTransport(lambda request: httpx.Response(401))
    with closing(JobClient("http://fake", BEARER, "forge/test", transport=transport)) as client:
        with pytest.raises(httpx.HTTPStatusError):
            serve(client, cfg, idle=0, once=True)


# --- R4-6: the exact credential scrub is the last step --------------------------------------------------

def test_a_cleaner_that_joins_a_split_token_leaves_none_in_the_finish_body(world):
    w = world()
    job = job_for(w.sha)
    split = " ".join([job["proxy_token"][:10], job["proxy_token"][10:], BEARER[:6], BEARER[6:]])  # the agent's separator
    sent = []
    _, cfg = w.forge({}, clean=lambda text, limit: text.replace(" ", ""))
    run = Run(Job.parse(job), SimpleNamespace(finish=lambda j, body: sent.append(body)), cfg)
    run.proxy = SimpleNamespace(receipt=lambda: None, close=lambda: None)
    run.finish("candidate", split, split, {"paths": ["a.py", split], "diff_stat": split})
    blob = json.dumps(sent)
    assert job["proxy_token"] not in blob and BEARER not in blob and "[REDACTED]" in blob


# --- R4-5: nothing of the agent uid outlives a stage ----------------------------------------------------

def sweep_namespace():
    namespace = {"__name__": "sweep"}  # not "__main__": the program's functions load and nothing runs
    exec(compile(isolation._SWEEP, "sweep", "exec"), namespace)
    return namespace


def run_sweep(monkeypatch, scans, uid=1000, told=None, wait=5.0, now=None, marked=lambda: True, order=None):
    """The helper's loop with os.kill, the /proc scan and the clock faked: nothing here can signal a process.
    `scans` are the answers to successive scans (True: a process of the uid is still there)."""
    kills, answers = [], list(scans)
    monkeypatch.setattr(os, "getuid", lambda: uid)
    monkeypatch.setattr(os, "geteuid", lambda: uid)
    ticks = iter(range(10_000))
    log = order if order is not None else []
    code = sweep_namespace()["run"](
        uid if told is None else told, wait, lambda pid, sig: log.append("kill") or kills.append((pid, sig)),
        lambda who: answers.pop(0) if answers else True, now or (lambda: next(ticks) * 0.01), lambda s: None,
        lambda: log.append("marked") or marked())
    return code, kills


def test_the_sweep_repeats_until_a_scan_finds_no_process_of_the_uid(monkeypatch):
    code, kills = run_sweep(monkeypatch, [True, True, True, False])
    assert code == 0 and kills == [(-1, signal.SIGKILL)] * 4


def test_the_sweep_gives_up_after_its_bound(monkeypatch):
    code, kills = run_sweep(monkeypatch, [], wait=0.05)  # something is always still there
    assert code == 1 and kills


def test_the_sweep_signals_nothing_as_root(monkeypatch):
    assert run_sweep(monkeypatch, [False], uid=0) == (2, [])


def test_the_sweep_signals_nothing_if_it_is_not_the_uid_it_was_told_to_sweep(monkeypatch):
    # e.g. a spawn that never dropped privileges: it would otherwise sweep its own user.
    assert run_sweep(monkeypatch, [False], uid=1000, told=10002) == (2, [])


def test_the_sweep_signals_nothing_without_the_forge_images_marker(monkeypatch):
    assert run_sweep(monkeypatch, [False], marked=lambda: False) == (3, [])


def test_the_marker_is_checked_before_the_first_kill(monkeypatch):
    order = []
    code, _ = run_sweep(monkeypatch, [True, False], order=order)
    assert code == 0 and order[0] == "marked" and order.index("marked") < order.index("kill")


def test_the_scan_sees_live_processes_of_the_uid_and_not_zombies_or_itself(tmp_path, monkeypatch):
    left = sweep_namespace()["left"]
    monkeypatch.setattr(os, "getpid", lambda: 7)

    def process(pid, uids, state):
        (tmp_path / str(pid)).mkdir()
        (tmp_path / str(pid) / "status").write_text(f"Name:\tx\nState:\t{state} (x)\nUid:\t{uids}\n")

    process(1, "0\t0\t0\t0", "S")
    process(7, "10002\t10002\t10002\t10002", "R")  # the helper itself
    process(8, "10002\t10002\t10002\t10002", "Z")  # dead, waiting to be reaped
    (tmp_path / "self").mkdir()  # not a pid
    assert left(10002, str(tmp_path)) is False
    process(9, "0\t10002\t10002\t10002", "S")  # the agent uid in any of the four ids
    assert left(10002, str(tmp_path)) is True


class FakeHelper:
    def __init__(self, returncode=0, hang=False):
        self.returncode, self.hang, self.killed = returncode, hang, False

    def wait(self, timeout=None):
        if self.hang and not self.killed:
            raise subprocess.TimeoutExpired("sweep", timeout)
        return self.returncode

    def kill(self):
        self.killed = True


def fake_helper(monkeypatch, helper):
    started = []
    monkeypatch.setattr(isolation, "_spawn", lambda uid, wait: started.append(uid) or helper)
    monkeypatch.setattr(os, "geteuid", lambda: 0)
    return started


def test_a_helper_that_exits_cleanly_is_done(monkeypatch):
    started = fake_helper(monkeypatch, FakeHelper(0))
    isolation.kill_agent_processes(10002)
    assert started == [10002]


@pytest.mark.parametrize("helper", [FakeHelper(1), FakeHelper(-9), FakeHelper(hang=True)], ids=["exit 1", "signal", "timeout"])
def test_a_helper_that_fails_dies_or_hangs_counts_as_survivors(monkeypatch, helper):
    fake_helper(monkeypatch, helper)
    with pytest.raises(isolation.AgentProcessesLeft):
        isolation.kill_agent_processes(10002)
    assert helper.hang is False or helper.killed


def test_a_helper_that_cannot_start_counts_as_survivors(monkeypatch):
    monkeypatch.setattr(os, "geteuid", lambda: 0)
    monkeypatch.setattr(isolation, "_spawn", lambda uid, wait: (_ for _ in ()).throw(OSError("no exec")))
    with pytest.raises(isolation.AgentProcessesLeft):
        isolation.kill_agent_processes(10002)


def test_the_helper_is_a_fresh_exec_as_the_agent_uid_with_an_empty_environment(monkeypatch):
    seen = {}

    class Popen:
        def __init__(self, argv, **kwargs):
            seen.update(argv=argv, **kwargs)

    monkeypatch.setattr(subprocess, "Popen", Popen)
    isolation._spawn(10002, 5)
    assert (seen["user"], seen["group"], seen["extra_groups"]) == (10002, 10002, [])
    assert seen["argv"][-1] == "10002" and seen["env"] == {} and seen["cwd"] == "/" and seen["argv"][0] == sys.executable
    assert "preexec_fn" not in seen and seen["stdin"] == seen["stdout"] == seen["stderr"] == subprocess.DEVNULL


@pytest.mark.parametrize("uid", [None, 0, 1000])
def test_no_sweep_without_a_distinct_nonroot_agent_uid(uid, monkeypatch):
    monkeypatch.setattr(os, "geteuid", lambda: 1000)  # the wrapper's own uid
    monkeypatch.setattr(isolation, "_spawn", lambda uid, wait: pytest.fail("started a helper"))
    isolation.kill_agent_processes(uid)  # returns quietly, never starts one


def test_every_stage_ends_with_the_sweep(monkeypatch, tmp_path):
    seen = []
    monkeypatch.setattr(isolation, "kill_agent_processes", seen.append)
    code, out = isolation.run_group(["true"], cwd=tmp_path, env={"PATH": os.environ["PATH"]}, uid=None, deadline=time.monotonic() + 60)
    assert code == 0 and seen == [None]


def test_agent_processes_that_outlive_a_stage_fail_the_job_with_a_plain_reason(world, monkeypatch):
    w = world()
    job = w.queue(job_for(w.sha))

    def left(uid):
        raise isolation.AgentProcessesLeft("agent processes outlived the stage")

    monkeypatch.setattr(isolation, "kill_agent_processes", left)
    client, cfg = w.forge(SCRIPT)
    with pytest.raises(isolation.AgentProcessesLeft):
        serve(client, cfg, once=True)
    done = finish_of(w, job)
    assert done["outcome"] == "needs_attention" and "agent processes outlived the stage" in done["checks"]["gate"]


# --- should-fix: a close is confirmed only by a 2xx -----------------------------------------------------

def test_a_redirect_is_not_a_confirmed_close(caplog):
    handle = ProxyHandle("http://fake", "tok", httpx.MockTransport(lambda request: httpx.Response(302, headers={"Location": "/x"})))
    caplog.set_level(logging.INFO)
    handle.close()
    warnings = [r for r in caplog.records if r.name == "fri_forge.job" and r.levelno == logging.WARNING]
    assert len(warnings) == 1 and "status 302" in warnings[0].getMessage()


def test_a_local_client_that_cannot_close_never_raises(caplog):
    handle = ProxyHandle("http://fake", "tok", httpx.MockTransport(lambda request: httpx.Response(200, json={"ok": True})))

    def broken():
        raise OSError("secret-path-text")

    handle._http.close = broken
    caplog.set_level(logging.INFO)
    handle.close()
    handle.release()
    assert "OSError" in caplog.text and "secret-path-text" not in caplog.text


def test_closing_twice_posts_once(caplog):
    posts = []

    def reply(request):
        posts.append(request.url.path)
        return httpx.Response(200, json={"ok": True})

    handle = ProxyHandle("http://fake", "tok", httpx.MockTransport(reply))
    handle.close()
    handle.close()
    handle.release()
    assert posts == ["/close"]


# --- should-fix: close before the final receipt ---------------------------------------------------------

def test_the_proxy_is_closed_before_the_final_receipt_is_read(world, monkeypatch):
    w = world()
    job = w.queue(job_for(w.sha))
    order = []
    for name in ("close", "receipt"):
        original = getattr(ProxyHandle, name)
        monkeypatch.setattr(ProxyHandle, name, lambda self, _o=original, _n=name: (order.append(_n), _o(self))[1])
    client, cfg = w.forge(SCRIPT)
    serve(client, cfg, once=True)
    done = finish_of(w, job)
    assert done["outcome"] == "candidate"
    assert order.index("close") < len(order) - 1 and order[order.index("close") + 1] == "receipt"
    assert tokens.verify_receipt(w.cfg.secret, done["spend"]["proxy_receipt"])
    assert w.ledger.totals(job["id"]).closed


# --- round 5: the last four fixes (D-030) -----------------------------------------------------------------

def sync_log(monkeypatch, fail_first_directory=False):
    """What os.fsync was asked to sync, in order ("dir" or "file"); the first directory sync can fail with EIO."""
    seen, failed = [], []
    real_fsync = os.fsync

    def record_sync(fd):
        kind = "dir" if stat.S_ISDIR(os.fstat(fd).st_mode) else "file"
        seen.append(kind)
        if kind == "dir" and fail_first_directory and not failed:
            failed.append(True)
            raise OSError(5, "EIO")
        real_fsync(fd)

    monkeypatch.setattr(os, "fsync", record_sync)
    return seen


def test_an_existing_ledger_syncs_its_directory_before_it_admits_anything(tmp_path, monkeypatch):
    path = tmp_path / "spend.jsonl"
    Ledger(path)  # the file exists now, as after a crash between creating it and syncing the directory
    seen = sync_log(monkeypatch)
    ledger = Ledger(path)
    ledger.reserve("aaaaaaaaaaaa", "2026-12", 6225, 1)
    assert seen[:2] == ["dir", "file"]


def test_a_failed_directory_sync_on_reopen_fails_closed_and_the_next_open_syncs_first(tmp_path, monkeypatch):
    path = tmp_path / "spend.jsonl"
    Ledger(path)
    seen = sync_log(monkeypatch, fail_first_directory=True)
    with pytest.raises(LedgerError):
        Ledger(path)
    ledger = Ledger(path)
    ledger.reserve("aaaaaaaaaaaa", "2026-12", 6225, 1)
    assert seen == ["dir", "dir", "file"]


def test_a_worker_ends_when_a_sweep_leaves_agent_processes(world, monkeypatch):
    w = world()
    first, second = w.queue(job_for(w.sha)), w.queue(job_for(w.sha))

    def left(uid):
        raise isolation.AgentProcessesLeft("agent processes outlived the stage")

    monkeypatch.setattr(isolation, "kill_agent_processes", left)  # a fake: nothing is signalled
    client, cfg = w.forge(SCRIPT)
    with pytest.raises(isolation.AgentProcessesLeft):
        serve(client, cfg, once=True)
    assert finish_of(w, first)["outcome"] == "needs_attention"
    assert w.core.jobs == [second] and second["id"] not in w.core.finishes  # never claimed
    assert not {job for job, _ in w.core.heartbeats} & {second["id"]}
    assert not (cfg.work_dir / first["id"]).exists()


def test_a_worker_ends_when_the_report_of_a_failed_sweep_does_not_get_through(world, monkeypatch):
    w = world()
    first, second = w.queue(job_for(w.sha)), w.queue(job_for(w.sha))

    def left(uid):
        raise isolation.AgentProcessesLeft("agent processes outlived the stage")

    def refused(job, body):
        raise httpx.ConnectError("core unreachable")

    monkeypatch.setattr(isolation, "kill_agent_processes", left)
    client, cfg = w.forge(SCRIPT)
    monkeypatch.setattr(client, "finish", refused)
    with pytest.raises(isolation.AgentProcessesLeft):
        serve(client, cfg, once=True)
    assert w.core.jobs == [second] and not w.core.finishes
    assert not (cfg.work_dir / first["id"]).exists()  # the cleanup still ran
    assert w.ledger.totals(first["id"]).closed


def zombie_scan(tmp_path, monkeypatch, *status_lines):
    monkeypatch.setattr(os, "getpid", lambda: 7)
    (tmp_path / "8").mkdir()
    (tmp_path / "8" / "status").write_text("Name:\tx\n" + "".join(f"{line}\n" for line in status_lines) + "Uid:\t10002\t10002\t10002\t10002\n")
    return sweep_namespace()["left"](10002, str(tmp_path))


@pytest.mark.parametrize("threads, live", [("Threads:\t2", True), ("Threads:\tx", True), ("Threads:\t1", False), (None, False)],
                         ids=["two threads", "not a number", "one thread", "no line"])
def test_a_zombie_leader_with_other_threads_is_not_done(tmp_path, monkeypatch, threads, live):
    lines = ["State:\tZ (zombie)"] + ([threads] if threads else [])
    assert zombie_scan(tmp_path, monkeypatch, *lines) is live


def test_closing_the_proxy_never_raises_whatever_the_transport_throws(caplog):
    def broken(request):
        raise OSError("secret-path-text")

    handle = ProxyHandle("http://fake", "tok", httpx.MockTransport(broken))
    caplog.set_level(logging.INFO)
    handle.close()
    warnings = [r for r in caplog.records if r.name == "fri_forge.job" and r.levelno == logging.WARNING]
    assert len(warnings) == 1 and "OSError" in warnings[0].getMessage() and "secret-path-text" not in caplog.text
