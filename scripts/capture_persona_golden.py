#!/usr/bin/env python3
"""Write tests/golden/persona/<context>.<variant>.json from today's prompt code, plus SOURCE.json and HASHES.json.

Rerun only for a deliberate prompt change; a clean `git status` after a rerun means nothing moved."""

import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(ROOT / 'src'), str(ROOT / 'tests')]

from persona_contexts import CONTEXTS  # noqa: E402
from persona_golden_build import GOLDEN, HASHED, build, render, sha  # noqa: E402


def main():
    GOLDEN.mkdir(parents=True, exist_ok=True)
    wanted = {f'{name}.{variant}.json' for name, case in CONTEXTS.items() for variant in case['variants']}
    for old in GOLDEN.glob('*.*.json'):
        if old.name not in wanted and old.name not in ('SOURCE.json', 'HASHES.json'):
            old.unlink()
    hashes = {}
    for name, case in CONTEXTS.items():
        for variant in case['variants']:
            (GOLDEN / f'{name}.{variant}.json').write_text(render(build(name, variant)), encoding='utf-8')
            hashes[f'{name}.{variant}'] = sha(render(build(name, variant, raw=True)))
    (GOLDEN / 'HASHES.json').write_text(render(hashes), encoding='utf-8')
    # The last commit to touch src/, so adding test-only commits (this one) doesn't change the record.
    commit = subprocess.run(['git', 'log', '-1', '--format=%H', '--', 'src'], cwd=ROOT, capture_output=True, text=True, check=True).stdout.strip()
    (GOLDEN / 'SOURCE.json').write_text(render({'commit': commit, 'sha256': {k: sha(v) for k, v in HASHED.items()}}),
                                        encoding='utf-8')
    print(f'{len(wanted)} golden files at {commit[:9]}')


if __name__ == '__main__':
    main()
