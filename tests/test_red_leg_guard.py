"""The red leg refuses to run in a session that can't import Red, whatever made its probe pass (fri #458 r3, B4)."""
import importlib.util
import os
import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def run(args, pythonpath, **env_extra):
    env = {k: v for k, v in os.environ.items() if k not in ('PYTHONPATH', 'FRI_RED_LEG')}
    env.update(PYTHONPATH=os.pathsep.join(map(str, pythonpath)), **env_extra)
    return subprocess.run([sys.executable, *args], cwd=ROOT, env=env, capture_output=True, text=True)


def collect_red(pythonpath, **env_extra):
    return run(['-m', 'pytest', '-q', '-p', 'no:cacheprovider', '--co', '-m', 'red', 'integration/compat_tests'],
               [ROOT / 'src', ROOT / 'integration', *pythonpath], **env_extra)


def test_a_red_leg_session_without_red_is_an_error_not_a_skip():
    assert importlib.util.find_spec('redbot') is None  # Fri's venv has no Red
    result = collect_red([], FRI_RED_LEG='1')
    assert result.returncode != 0
    assert 'the red leg cannot import redbot' in result.stdout + result.stderr


def test_red_seen_only_through_a_shadowed_sitecustomize_is_refused(tmp_path):
    # Sol's round-3 route: Red is importable only through one sitecustomize.py, so a probe in that environment
    # passes; the leg's session puts another sitecustomize.py (the offline guard's) first, and Red is gone there.
    (tmp_path / 'red' / 'redbot').mkdir(parents=True)
    (tmp_path / 'red' / 'redbot' / '__init__.py').write_text('')
    (tmp_path / 'venv_site').mkdir()
    (tmp_path / 'venv_site' / 'sitecustomize.py').write_text(f'import sys\nsys.path.append({str(tmp_path / "red")!r})\n')
    (tmp_path / 'guard').mkdir()
    (tmp_path / 'guard' / 'sitecustomize.py').write_text('')
    probe = run(['-c', 'import redbot'], [tmp_path / 'venv_site'])
    assert probe.returncode == 0, probe.stderr  # the probe's environment sees Red
    session = [tmp_path / 'guard', tmp_path / 'venv_site']
    assert collect_red(session).returncode in (0, 5)  # without the guard the leg would pass having run nothing
    refused = collect_red(session, FRI_RED_LEG='1')
    assert refused.returncode != 0
    assert 'the red leg cannot import redbot' in refused.stdout + refused.stderr


def test_the_script_runs_the_red_leg_with_the_marker_set():
    script = (ROOT / 'scripts' / 'offline-checks.sh').read_text()
    leg = re.search(r'^\s*red\) suite red run .*?;;', script, re.M | re.S).group(0)
    assert 'env FRI_RED_LEG=1 "$GENE_VENV/bin/python" -m pytest' in leg
