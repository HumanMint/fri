"""scripts/offline-checks.sh runs its shares side by side; a stub stands in for Fri's Python, so no suite runs here."""
import os
import signal
import subprocess
import time
from pathlib import Path

import pytest

SCRIPT = Path(__file__).parents[1] / 'scripts/offline-checks.sh'


@pytest.fixture
def start(tmp_path):
    """Starts the integration leg (four shares, then its timed tests), whose stub suites log their PID and `body`."""
    log = tmp_path / 'log'
    log.touch()
    (tmp_path / 'tmp').mkdir()
    (tmp_path / 'bin').mkdir()
    running = []

    def begin(body):
        python = tmp_path / 'bin/python'
        python.write_text(f'#!/bin/sh\ncase "$*" in *pytest*) ;; *) exit 0 ;; esac\necho $$ $FRI_SHARD >> {log}\n{body}\n')
        python.chmod(0o755)
        env = {k: v for k, v in os.environ.items() if not k.startswith('FRI_')}
        script = subprocess.Popen([SCRIPT, 'check', 'integration'], stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                  text=True, env=env | {'FRI_VENV': str(tmp_path), 'OFFLINE_ISOLATION': 'python',
                                                        'TMPDIR': str(tmp_path / 'tmp')})
        running.append(script)
        return script

    def shares():
        return [line.split() for line in log.read_text().splitlines()]

    begin.shares = shares
    yield begin
    for script in running:
        script.kill()
        script.communicate(timeout=30)


def alive(pid):
    try:
        os.kill(int(pid), 0)
    except ProcessLookupError:
        return False
    return True


def wait_for(condition):
    deadline = time.monotonic() + 20
    while not condition():
        assert time.monotonic() < deadline
        time.sleep(0.02)


def test_every_share_runs_and_one_failure_fails_the_check(start):
    script = start('[ "$FRI_SHARD" != 1/4 ]')
    output, _ = script.communicate(timeout=30)
    assert script.returncode == 1 and 'one or more offline checks failed' in output
    assert sorted(share for _, share in start.shares()) == ['0/4', '1/4', '2/4', '3/4', 'alone']


@pytest.mark.parametrize('number', [signal.SIGTERM, signal.SIGINT, signal.SIGHUP])
def test_a_signal_to_the_script_alone_stops_its_shares(start, tmp_path, number):
    script = start('exec sleep 10')
    wait_for(lambda: len(start.shares()) == 2)
    script.send_signal(number)
    script.communicate(timeout=30)  # Ends once no share holds the output open.
    assert script.returncode == 128 + number
    assert len(start.shares()) == 2
    wait_for(lambda: not any(alive(pid) for pid, _ in start.shares()))  # A dead one stays visible until it is reaped.
    assert not list((tmp_path / 'tmp').iterdir())


def test_no_share_starts_after_the_script_is_killed(start):
    script = start('exec sleep 1')
    wait_for(lambda: len(start.shares()) == 2)
    script.kill()
    script.communicate(timeout=30)  # Reads before it reaps, so the script is a zombie meanwhile.
    assert len(start.shares()) == 2
