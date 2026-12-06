"""offline-checks.sh stops a leg that never ends and reports it, run under bash against throwaway dirs."""

import os
import re
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / 'scripts' / 'offline-checks.sh'
# The script's own condition: without coreutils timeout the legs run with no limit.
pytestmark = pytest.mark.skipif(not any(os.access(p, os.X_OK) for p in ('/usr/bin/timeout', '/bin/timeout')),
                                reason='no timeout command here')


def functions():
    text = SCRIPT.read_text()
    return ''.join(re.search(rf'^{name}\(\) {{.*?^}}\n', text, re.M | re.S).group(0) for name in ('run', 'suite'))


def leg(tmp_path, limit, command):
    for folder in ('home', 'tmp', 'config', 'cache', 'logs'):
        (tmp_path / folder).mkdir()
    program = (
        f'set -euo pipefail\nWORK={tmp_path}\nfailed=0\nLEG_LIMIT={limit}\n'
        + functions()
        + f"suite hung run '' 0 sh -c '{command}'\necho failed=$failed\necho outer=$(ps -o pgid= -p $$)\n"
    )
    return subprocess.run(['bash', '-c', program], capture_output=True, text=True, timeout=60)


def test_a_leg_that_never_ends_is_stopped_and_reported(tmp_path):
    result = leg(tmp_path, '2s', 'echo stack-dump-line; exec sleep 600')
    assert result.returncode == 0, result.stderr
    assert 'hung TIMED OUT after 2s' in result.stdout
    assert '    stack-dump-line' in result.stdout
    assert 'failed=1' in result.stdout


def test_a_leg_inside_its_limit_is_untouched(tmp_path):
    result = leg(tmp_path, '30s', 'echo fine')
    assert 'hung         ok      fine' in result.stdout
    assert 'failed=0' in result.stdout


def test_the_leg_stays_in_the_scripts_process_group(tmp_path):
    """So stopping the script by its group stops the leg too (timeout --foreground)."""
    result = leg(tmp_path, '30s', 'ps -o pgid= -p $$')
    inner = re.search(r'^hung +ok +(\d+)$', result.stdout, re.M)
    outer = re.search(r'^outer= *(\d+)$', result.stdout, re.M)
    assert inner and outer, result.stdout + result.stderr
    assert inner.group(1) == outer.group(1)
