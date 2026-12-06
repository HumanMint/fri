"""offline-checks.sh stops a leg that never ends and reports it, run under bash against throwaway dirs."""

import re
import subprocess
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / 'scripts' / 'offline-checks.sh'


def functions():
    text = SCRIPT.read_text()
    return ''.join(re.search(rf'^{name}\(\) {{.*?^}}\n', text, re.M | re.S).group(0) for name in ('run', 'suite'))


def leg(tmp_path, limit, command):
    for folder in ('home', 'tmp', 'config', 'cache', 'logs'):
        (tmp_path / folder).mkdir()
    program = (
        f'set -euo pipefail\nWORK={tmp_path}\nfailed=0\nLEG_LIMIT={limit}\n'
        + functions()
        + f"suite hung run '' 0 sh -c '{command}'\necho failed=$failed\n"
    )
    return subprocess.run(['bash', '-c', program], capture_output=True, text=True, timeout=60)


def test_a_leg_that_never_ends_is_stopped_and_reported(tmp_path):
    result = leg(tmp_path, '2s', 'echo stack-dump-line; sleep 600')
    assert result.returncode == 0, result.stderr
    assert 'hung TIMED OUT after 2s' in result.stdout
    assert '    stack-dump-line' in result.stdout
    assert 'failed=1' in result.stdout


def test_a_leg_inside_its_limit_is_untouched(tmp_path):
    result = leg(tmp_path, '30s', 'echo fine')
    assert 'hung         ok      fine' in result.stdout
    assert 'failed=0' in result.stdout
