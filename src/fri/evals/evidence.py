"""Evidence pack builder (I-12): everything a scorer needs for one draft bundle, scrubbed, in one folder.

    python -m fri.evals.evidence --bundle ID --fri SHA --gene SHA --fri-base SHA --gene-base SHA \\
        --fri-repo PATH --gene-repo PATH --out DIR \\
        [--records DIR] [--history DIR] [--transcripts DIR] [--checks FILE ...] [--ci] \\
        [--findings DIR ...] [--limits FILE] [--deny-file FILE]

The SHAs are full 40-character commits that exist in the two local clones. `--out` must not be inside a git
work tree and must be absent or empty. `--records` and `--history` are I-12 run records (`.json` or `.jsonl`)
and the per-key history `compare()` reads; `--transcripts` holds I-11 `.jsonl` files; `--checks` are saved
pytest, ruff or `scripts/offline-checks.sh` output; `--ci` also reads the check runs of the exact SHAs with
`gh api` (GET only). The builder only collects: it runs no eval, makes no model call and writes no state.

Every output is scrubbed before anything is written. It refuses (exit 1, naming the file, line and rule, never
the matched text, and writing nothing) on an absolute path, a snowflake-sized number outside a SHA or digest,
a `proxy_token`, anything that looks like a credential, a host name, or a `--deny-file` term. A section with
no input is left out and named **missing** in README.md, because a scorer caps a category without evidence.
"""

import argparse
import json
import math
import re
import shutil
import subprocess
import sys
import tempfile
from collections import defaultdict
from datetime import UTC, datetime
from pathlib import Path

from fri.evals.baselines import compare

SLUGS = {'fri': 'HumanMint/fri', 'gene': 'HumanMint/gene'}
SHA = re.compile(r'[0-9a-f]{40}')
NAME = re.compile(r'[\w.-]+')
# A SHA-1, a SHA-256, a 16-character key id and a 32-character run id are not snowflakes unless all digits.
DIGEST = re.compile(r'\b[0-9a-f]{16,64}\b')
DIGEST_LENGTHS = (16, 32, 40, 64)
SCRUB = {
    'absolute path': re.compile(r'(?<![\w.~-])/(?:Users|home|tmp|private|var/folders)/|\b[A-Za-z]:\\'),
    'snowflake-sized number': re.compile(r'\d{15,}'),
    'proxy_token': re.compile(r'(?i)proxy_token'),
    'credential': re.compile(r'\bsk-[\w-]{6,}|(?i:\bbearer\s+\S)|'
                             r'(?i:\w*(?:token|key|secret)\w*\\?["\']?\s*[:=]\s*\\?["\']?[\w+/=.-]{20,})'),
    'host name': re.compile(r'(?i)(?<![\w-])[\w-]+\.ts\.net\b'),
}
PYTEST = re.compile(r'\d+ (?:passed|failed|errors?|skipped|xfailed|xpassed|deselected)\b.* in [\d.]+s')
OFFLINE = re.compile(r'^\S+\s+(?:ok|FAILED)\b|all offline checks passed|^All checks passed!|^Found \d+ errors?')


class PackError(Exception):
    pass


def git(repo, *args):
    done = subprocess.run(['git', '-C', str(repo), *args], capture_output=True, text=True)
    if done.returncode:
        raise PackError(f'git {args[0]} failed in a repository the builder was given')
    return done.stdout


def dumps(value):
    return json.dumps(value, indent=2, sort_keys=True, ensure_ascii=False) + '\n'


# --- sections -------------------------------------------------------------------------------------------

def diff_md(repos):
    out = ['# Diff summary\n']
    for name, (repo, base, head) in repos.items():
        log = git(repo, 'log', '--format=%H %s', f'{base}..{head}').strip() or '(no commits)'
        stat = git(repo, 'diff', '--no-color', '--stat=200', base, head).strip() or '(no changes)'
        out.append(f'## {name}\n\n`{base}..{head}`\n\n### commits\n\n```\n{log}\n```\n\n'
                   f'### diff --stat\n\n```\n{stat}\n```\n')
    return '\n'.join(out)


def read_records(directory):
    """Run records from `.json` (one record or a list) and `.jsonl` files, once per run_id."""
    found = {}
    for path in sorted(Path(directory).glob('*.json*')):
        text = path.read_text(encoding='utf-8')
        try:
            loaded = json.loads(text)
            rows = loaded if isinstance(loaded, list) else [loaded]
        except ValueError:
            rows = [json.loads(line) for line in text.splitlines() if line.strip()]
        for row in rows:
            if isinstance(row, dict) and 'record' in row:
                found[row['run_id']] = row
    return sorted(found.values(), key=lambda r: (r['at'], r['run_id']))


def eval_sections(records, history, fri_sha):
    """{suite: {"suite", "keys": [...]}}: records grouped by key, with compare() against the history."""
    by_key = defaultdict(list)
    for record in records:
        by_key[record['key_id']].append(record)
    suites = defaultdict(list)
    for key_id, runs in sorted(by_key.items()):
        key = runs[0]['key']
        if not NAME.fullmatch(key['suite']):
            raise PackError('a record names a suite that is not a plain name')
        suites[key['suite']].append({
            'key_id': key_id, 'key': key,
            'responder': key['responder'], 'grader': key['grader'], 'bundle': key.get('bundle'),
            'compare': compare(runs, history) if history else None,
            'runs': [{'run_id': r['run_id'], 'at': r['at'], 'fri_sha': r['fri_sha'],
                      'on_this_bundle': r['fri_sha'] == fri_sha, 'cases': r['cases'],
                      'counts': {o: sum(c['outcome'] == o for c in r['cases'].values())
                                 for o in ('pass', 'fail', 'unresolved')}} | ({'metrics': r['metrics']}
                                                                              if 'metrics' in r else {})
                     for r in runs]})
    return {suite: {'suite': suite, 'keys': keys} for suite, keys in sorted(suites.items())}


def spend(records):
    totals = defaultdict(lambda: {'cases': 0, 'tokens': 0, 'cost_micros': 0})
    for record in records:
        for case in record['cases'].values():
            row = totals[(case.get('provider') or 'unknown', case.get('model') or 'unknown')]
            row['cases'] += 1
            row['tokens'] += case.get('tokens') or 0
            row['cost_micros'] += case.get('cost_micros') or 0
    rows = [{'provider': p, 'model': m, **row} for (p, m), row in sorted(totals.items())]
    return {'by_model': rows, 'total': {k: sum(r[k] for r in rows) for k in ('cases', 'tokens', 'cost_micros')}}


def percentile(values, p):
    return values[max(math.ceil(p / 100 * len(values)) - 1, 0)]


def latency(records):
    times = defaultdict(list)
    for record in records:
        times[record['key']['suite']] += [c['elapsed_ms'] for c in record['cases'].values()
                                          if isinstance(c.get('elapsed_ms'), (int, float))]
    return {suite: {'cases': len(v), 'p50_ms': percentile(sorted(v), 50), 'p95_ms': percentile(sorted(v), 95)}
            for suite, v in sorted(times.items()) if v}


def ci_runs(slug, sha):
    """The check runs of one commit. `gh api` with its default GET: nothing is created or changed."""
    done = subprocess.run(['gh', 'api', '--paginate', f'repos/{slug}/commits/{sha}/check-runs', '--jq',
                           '.check_runs[] | {name, status, conclusion, url: .html_url}'],
                          capture_output=True, text=True)
    if done.returncode:
        raise PackError(f'gh api could not read the check runs of {slug}')
    return sorted((json.loads(line) for line in done.stdout.splitlines() if line.strip()),
                  key=lambda r: (r['name'], r['url']))


def local_checks(paths):
    """The summary lines of saved pytest, ruff and offline-checks output; the file's basename only."""
    rows = []
    for path in map(Path, paths):
        lines = [x.strip() for x in path.read_text(encoding='utf-8', errors='replace').splitlines()
                 if PYTEST.search(x) or OFFLINE.search(x.strip())]
        bad = any(re.search(r'\bFAILED\b|\b[1-9]\d* (?:failed|errors?)\b', x) for x in lines)
        rows.append({'file': path.name, 'result': 'unknown' if not lines else 'failed' if bad else 'passed',
                     'lines': lines})
    return rows


def findings_md(folders):
    """One line per review report: file, its `Reviewer:` line and its last non-empty line (the verdict)."""
    out = []
    for folder in map(Path, folders):
        for path in sorted(folder.glob('*.md')):
            text = [x.strip() for x in path.read_text(encoding='utf-8').splitlines() if x.strip()]
            reviewer = next((x for x in text if re.match(r'\W*Reviewer\b', x)), 'Reviewer: (none)')
            out.append(f'- `{folder.name}/{path.name}`: {reviewer} | verdict: '
                       + (text[-1][:300] if text else '(empty report)'))
    return '# Review findings\n\n' + '\n'.join(out) + '\n' if out else None


def transcripts(folder):
    """{name: text} for each `.jsonl` file, every line checked to be a JSON object."""
    out = {}
    for path in sorted(Path(folder).glob('*.jsonl')):
        text = path.read_text(encoding='utf-8')
        for number, line in enumerate(text.splitlines(), 1):
            try:
                if line.strip() and not isinstance(json.loads(line), dict):
                    raise ValueError
            except ValueError:
                raise PackError(f'transcripts/{path.name}:{number}: not a JSON object') from None
        out[path.name] = text if text.endswith('\n') or not text else text + '\n'
    return out


# --- scrub and write ------------------------------------------------------------------------------------

def scrub(name, text, deny=()):
    """Raise PackError naming the file, line and rule (never the text) if `text` holds anything forbidden."""
    for number, line in enumerate(text.splitlines(), 1):
        masked = DIGEST.sub(lambda m: '' if len(m.group()) in DIGEST_LENGTHS and not m.group().isdigit()
                            else m.group(), line)
        for rule, pattern in SCRUB.items():
            if pattern.search(masked if rule == 'snowflake-sized number' else line):
                raise PackError(f'{name}:{number}: {rule}')
        if any(term.lower() in line.lower() for term in deny):
            raise PackError(f'{name}:{number}: deny-file term')


def inside_work_tree(path):
    parent = path.resolve()
    while not parent.exists():
        parent = parent.parent
    return subprocess.run(['git', '-C', str(parent), 'rev-parse', '--is-inside-work-tree'],
                          capture_output=True, text=True).stdout.strip() == 'true'


def write_pack(out, files):
    """All files or none: written beside `out`, then renamed into place."""
    out.parent.mkdir(parents=True, exist_ok=True)
    staging = Path(tempfile.mkdtemp(dir=out.parent, prefix='.pack-'))
    try:
        for name, text in files.items():
            (staging / name).parent.mkdir(parents=True, exist_ok=True)
            (staging / name).write_text(text, encoding='utf-8')
        if out.exists():
            out.rmdir()
        staging.rename(out)
    except BaseException:
        shutil.rmtree(staging, ignore_errors=True)
        raise


# --- build ----------------------------------------------------------------------------------------------

def build_pack(a):
    for label, value in (('--fri', a.fri), ('--gene', a.gene), ('--fri-base', a.fri_base),
                         ('--gene-base', a.gene_base)):
        if not SHA.fullmatch(value):
            raise PackError(f'{label} must be a full 40-character lowercase SHA')
    if not NAME.fullmatch(a.bundle):
        raise PackError('--bundle must be a plain name')
    out = Path(a.out)
    if inside_work_tree(out):
        raise PackError('--out is inside a git work tree; use a private folder outside both repositories')
    if out.exists() and (not out.is_dir() or any(out.iterdir())):
        raise PackError('--out already exists and is not empty')
    repos = {'fri': (a.fri_repo, a.fri_base, a.fri), 'gene': (a.gene_repo, a.gene_base, a.gene)}
    for repo, base, head in repos.values():
        for sha in (base, head):
            git(repo, 'cat-file', '-e', sha + '^{commit}')
    deny = [x.strip() for x in Path(a.deny_file).read_text(encoding='utf-8').splitlines() if x.strip()] \
        if a.deny_file else []

    records = read_records(a.records) if a.records else []
    files = {'diff.md': diff_md(repos)}
    index = [('bundle.json', 'present', 'bundle id, SHAs and bases'),
             ('diff.md', 'present', 'commits and diffstat per repository')]
    files['bundle.json'] = dumps({
        'bundle': a.bundle, 'built_at': datetime.now(UTC).isoformat(timespec='seconds'),
        'fri': {'sha': a.fri, 'base': a.fri_base}, 'gene': {'sha': a.gene, 'base': a.gene_base}})

    checks = {}
    if a.checks:
        checks['local'] = local_checks(a.checks)
    if a.ci:
        checks['ci'] = {name: {'sha': sha, 'repository': SLUGS[name], 'runs': ci_runs(SLUGS[name], sha)}
                        for name, sha in (('fri', a.fri), ('gene', a.gene))}
    if checks:
        files['checks.json'] = dumps(checks)
    index.append(('checks.json', 'present' if checks else '**missing**',
                  'CI check runs and saved local results' if checks else 'no --checks file and no --ci'))

    suites = eval_sections(records, a.history, a.fri) if records else {}
    for suite, section in suites.items():
        files[f'evals/{suite}.json'] = dumps(section)
    note = '' if a.history else ' (no --history: comparisons not run)'
    index.append(('evals/', 'present' if suites else '**missing**',
                  f'{len(suites)} suites: {", ".join(suites)}{note}' if suites else 'no run records (--records)'))

    moved = transcripts(a.transcripts) if a.transcripts else {}
    for name, text in moved.items():
        files[f'transcripts/{name}'] = text
    index.append(('transcripts/', 'present' if moved else '**missing**',
                  f'{len(moved)} files' if moved else 'no I-11 transcripts (--transcripts)'))

    for name, body in (('spend.json', spend(records) if records else None),
                       ('latency.json', latency(records) if records else None)):
        if body:
            files[name] = dumps(body)
        index.append((name, 'present' if body else '**missing**', 'from run records' if body
                      else 'no run records (--records)'))

    found = findings_md(a.findings or [])
    if found:
        files['findings.md'] = found
    index.append(('findings.md', 'present' if found else '**missing**',
                  'one line per review report' if found else 'no review reports (--findings)'))

    limits = Path(a.limits).read_text(encoding='utf-8').strip() if a.limits else ''
    index.append(('Known limits', 'present' if limits else '**missing**',
                  'from --limits' if limits else 'no --limits file'))
    files['README.md'] = '\n'.join([
        f'# Evidence pack: {a.bundle}', '',
        f'Fri `{a.fri}` (base `{a.fri_base}`), Gene `{a.gene}` (base `{a.gene_base}`). Synthetic data only.',
        'A category with no evidence here is capped at 6; every missing section is named below.', '',
        '## Index', '', *(f'- `{n}`: {s}, {d}' for n, s, d in index), '',
        '## Known limits', '', limits or '**missing**: none supplied.', ''])

    for name, text in files.items():
        scrub(name, text, deny)
    return out, dict(sorted(files.items()))


def main(argv=None):
    p = argparse.ArgumentParser(prog='python -m fri.evals.evidence', description=__doc__.split('\n')[0])
    for flag in ('bundle', 'fri', 'gene', 'fri-base', 'gene-base', 'fri-repo', 'gene-repo', 'out'):
        p.add_argument('--' + flag, required=True)
    for flag in ('records', 'history', 'transcripts', 'limits', 'deny-file'):
        p.add_argument('--' + flag)
    p.add_argument('--checks', nargs='+')
    p.add_argument('--findings', nargs='+')
    p.add_argument('--ci', action='store_true')
    try:
        out, files = build_pack(p.parse_args(argv))
        write_pack(out, files)
    except (PackError, OSError, ValueError, KeyError) as error:
        print('evidence: refused: ' + (str(error) if isinstance(error, PackError) else type(error).__name__),
              file=sys.stderr)
        return 1
    print(f'evidence: wrote {len(files)} files')
    return 0


if __name__ == '__main__':
    sys.exit(main())
