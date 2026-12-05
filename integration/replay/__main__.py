"""Print replay reports. Scripted mode is offline; --live-model calls the real provider.

    python -m replay [--scenario NAME ...] [--report FILE] [--transcripts DIR [--fri-sha SHA]]
    python -m replay --live-model --auth SESSION.json --max-calls N [--model M --effort E]

Live mode uses a real subscription session, which may refresh and rewrite it. Use only a session
dedicated to evaluation, never the production session or a copy of its rotating refresh token.
Nothing is posted to Discord and no live controller or member history is touched.
"""

import argparse
import json
import subprocess
import sys
from pathlib import Path

from .harness import failures, run
from .scenarios import SCENARIOS
from .transcript import SHA, write


def fri_sha(args):
    if args.fri_sha:
        return args.fri_sha
    try:
        done = subprocess.run(['git', 'rev-parse', 'HEAD'], cwd=Path(__file__).parent, capture_output=True,
                              text=True, check=True)
        return done.stdout.strip() or 'unknown'
    except (OSError, subprocess.CalledProcessError):
        return 'unknown'


def main(argv=None):
    parser = argparse.ArgumentParser(prog='python -m replay')
    parser.add_argument('--scenario', action='append', choices=[s.name for s in SCENARIOS])
    parser.add_argument('--report', help='write the JSON report here instead of stdout')
    parser.add_argument('--transcripts', help='write one transcript v1 JSONL per scenario into this directory')
    parser.add_argument('--fri-sha', help='recorded in transcripts (default: git HEAD, else "unknown")')
    parser.add_argument('--live-model', action='store_true', help='call the real provider (opt-in)')
    parser.add_argument('--auth', help='dedicated evaluation session file (live mode only)')
    parser.add_argument('--max-calls', type=int, help='hard provider-call budget across all scenarios')
    parser.add_argument('--model')
    parser.add_argument('--effort', default='high')
    args = parser.parse_args(argv)
    if args.max_calls is not None and args.max_calls < 1:
        parser.error('--max-calls must be positive')
    if args.transcripts and args.live_model:
        parser.error('--transcripts is for scripted runs only')
    selected = [s for s in SCENARIOS if not args.scenario or s.name in args.scenario]
    options = {}
    if args.live_model:
        if not args.auth or not args.max_calls:
            parser.error('--live-model requires --auth and a positive --max-calls budget')
        import httpx

        from fri.subscription import Subscription
        # A factory: each scenario creates and closes its transport inside its own event loop.
        options.update(live=httpx.AsyncHTTPTransport, subscription=Subscription(args.auth))
    if args.model:
        options['chat_model'] = (args.model, args.effort)
    remaining, reports = args.max_calls, []
    sha = fri_sha(args) if args.transcripts else None
    if sha is not None and not SHA.fullmatch(sha):
        parser.error('--fri-sha must be a hex commit SHA or "unknown"')
    for scenario in selected:
        if remaining is not None and remaining <= 0:
            reports.append({'scenario': scenario.name, 'skipped': 'model budget exhausted'})
            continue
        after = (lambda replay: write(replay, args.transcripts, sha)) if args.transcripts else None
        report = run(scenario, max_calls=remaining, after=after, **options)
        reports.append(report)
        if remaining is not None:
            remaining -= report['model_calls']
    output = json.dumps({'reports': reports, 'budget_remaining': remaining}, indent=2)
    if args.report:
        with open(args.report, 'w') as handle:
            handle.write(output+'\n')
    else:
        print(output)
    return 1 if failures(reports) else 0


if __name__ == '__main__':
    sys.exit(main())
