"""Keyed eval baselines (I-12): a score is compared only with history measured on the identical key.

The key names what was measured and by what: evaluator code, fixtures, responder, grader and an optional
growth bundle. History is an append-only JSONL file per key, kept in a directory the caller names (never in
a repository). Nothing here calls a model.
"""

import hashlib
import json
import os
import re
import statistics
import uuid
from datetime import UTC, datetime
from pathlib import Path

from fri.privacy import clean

PACKAGE = Path(__file__).resolve().parent.parent
FIELDS = ('evaluator', 'fixtures', 'responder', 'grader', 'bundle', 'mode', 'grader_prompt')
# How a run was measured and graded: a comparison across a difference in any of these is refused (F-8).
GRADING = ('mode', 'grader', 'grader_prompt')
WINDOW, MIN_RUNS, STABLE, MAX_UNRESOLVED = 10, 5, 0.9, 0.1
_UNSET = object()


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(',', ':'))


def canonical_digest(value):
    return hashlib.sha256(canonical(value).encode()).hexdigest()


# --- fixtures -------------------------------------------------------------------------------------------

# Suites whose cases come from a Python function, by (module, function). The rest are built inside their
# evaluate(), so fixtures() falls back to a digest of that module's source: `{"source": <sha256>}`.
SUITES = {name: ('fri_eval', function) for name, function in (
    ('voice', 'cases'), ('controls', 'control_cases'), ('diagnosis', 'diagnosis_cases'),
    ('settings', 'settings_cases'), ('pronouns', 'pronoun_cases'), ('foundation', 'foundation_cases'),
    ('endings', 'ending_cases'), ('sass', 'sass_cases'), ('friend', 'friend_cases'),
    ('model-text', 'model_text_cases'))}
SUITES |= {'requests': ('fri_request_eval', 'cases'), 'loops': ('fri_loops_eval', 'cases'),
           'times': ('fri_times_eval', 'cases'), 'memory': ('fri_memory_eval', 'cases'),
           'recall': ('fri_recall_eval', 'cases'), 'stills': ('fri_stills_eval', 'cases'),
           'images': ('fri_eval', None), 'continuity': ('fri_continuity_eval', None),
           'image-sharing': ('fri_image_share_eval', None), 'image-sharing-detailed': ('fri_image_share_eval', None)}


def module_source(name):
    return hashlib.sha256((PACKAGE / (name + '.py')).read_bytes()).hexdigest()


def fixture_file(suite):
    return Path(__file__).resolve().parent / 'fixtures' / (suite + '.json')


CANARY = re.compile(r'canary-[0-9a-f]{12}')  # Same shape as integration/replay's canary_token().


def held_out_root(suite):
    return fixture_file(suite).parent / 'held_out' / suite


def held_out_files(suite):
    """Files of a held-out suite (I-8 `skill-<intent>`): a folder under fixtures/held_out/, never shown to the drafter."""
    return sorted(p for p in held_out_root(suite).rglob('*') if p.is_file())


def unique_keys(name, pairs):
    """A repeated key would let decoding drop a value before the canary check sees it."""
    if len(pairs) != len({k for k, _ in pairs}):
        raise ValueError(f'{name}: a repeated key')
    return dict(pairs)


def strings(value):
    """Every key and string value inside a decoded JSON value."""
    if isinstance(value, dict):
        for k, v in value.items():
            yield k
            yield from strings(v)
    elif isinstance(value, list):
        for v in value:
            yield from strings(v)
    elif isinstance(value, str):
        yield value


def held_out_cases(suite, files):
    """Each file is {"canary", "cases"}. After decoding, the canary field holds one token, that token appears nowhere
    else (keys and values included), and no two files share one, so a token can never reach a model or a record."""
    cases, seen = [], set()
    for path in files:
        name = str(path.relative_to(held_out_root(suite)))
        data = json.loads(path.read_text(), object_pairs_hook=lambda pairs: unique_keys(name, pairs))
        token = data.get('canary') if isinstance(data, dict) else None
        if not isinstance(token, str) or not CANARY.fullmatch(token):
            raise ValueError(f'{name}: the canary field must hold one canary token')
        if token in seen:
            raise ValueError(f'{name}: canary shared with another file')
        seen.add(token)
        rest = {k: v for k, v in data.items() if k != 'canary'}
        # The text as written and as the responder's own cleaning would send it (clean() drops NULs).
        if any(CANARY.search(text) or CANARY.search(clean(text, len(text))) for text in strings(rest)):
            raise ValueError(f'{name}: a canary token outside the canary field')
        cases += [{'text': case['message'], **case} for case in data['cases']]
    return cases


def fixtures(suite):
    """The suite's cases as plain JSON-able data (tuples become lists)."""
    if files := held_out_files(suite):
        return held_out_cases(suite, files)
    if (path := fixture_file(suite)).exists():
        loaded = json.loads(path.read_text())
        return loaded['cases'] if isinstance(loaded, dict) else loaded
    from importlib import import_module
    if suite not in SUITES:
        raise ValueError('unknown eval suite: ' + suite)
    module, function = SUITES[suite]
    loaded = import_module('fri.' + module)
    try:
        if suite == 'images':
            cases = [*loaded.image_cases(), *loaded.link_cases()]
        elif function:
            cases = getattr(loaded, function)()
        else:
            raise TypeError
        return json.loads(json.dumps(cases))
    except TypeError:  # Cases built inside evaluate(), or holding objects: the module's source stands in.
        return [{'source': module_source(module)}]


def fixtures_digest(suite):
    """A held-out suite's digest covers its folder's bytes: a sorted list of (path, sha256 of bytes) pairs, so file
    boundaries can't collide. Other suites hash their cases, as before."""
    if (root := held_out_root(suite)).is_dir():  # An emptied folder is a change, not an unknown suite.
        files = held_out_files(suite)
        return canonical_digest([[str(f.relative_to(root)), hashlib.sha256(f.read_bytes()).hexdigest()] for f in files])
    return canonical_digest(fixtures(suite))


def metric_specs(suite):
    """{name: {"direction", "min_delta"}} from the suite's JSON fixture file; none for today's suites."""
    path = fixture_file(suite)
    declared = json.loads(path.read_text()).get('metrics', {}) if path.exists() else {}
    declared = declared if isinstance(declared, dict) else {}
    return {name: {'direction': spec, 'min_delta': 0} if isinstance(spec, str) else
            {'direction': spec['direction'], 'min_delta': spec.get('min_delta', 0)}
            for name, spec in declared.items()}


def evaluator_digest():
    """Source of fri_eval.py and every fri_*_eval.py, which hold the graders' prompts."""
    names = sorted({'fri_eval.py', *(p.name for p in PACKAGE.glob('fri_*_eval.py'))})
    return hashlib.sha256(b''.join(n.encode() + b'\0' + (PACKAGE / n).read_bytes() for n in names)).hexdigest()


# --- key and record -------------------------------------------------------------------------------------

def grader_prompt_digest():
    """sha256 of everything that instructs a grader: each eval module's `GRADER` and `JUDGE`, keyed by module and
    attribute, plus the shared wrapper every Claude analysis call prepends (`fri_agent_model.BOUNDARY`)."""
    from importlib import import_module
    names = sorted({'fri_eval', *(p.stem for p in PACKAGE.glob('fri_*_eval.py'))})
    prompts = {f'{n}.{a}': getattr(module, a) for n in names for a in ('GRADER', 'JUDGE')
               if isinstance(getattr(module := import_module('fri.' + n), a, None), str)}
    prompts['fri_agent_model.BOUNDARY'] = import_module('fri.fri_agent_model').BOUNDARY
    return canonical_digest(prompts)


def key(suite, responder, grader, bundle=None, mode=None):
    """The I-12 key. `bundle` None leaves the field out, so a run with no bundle keeps its old key_id. A dev run
    (`mode="dev"`) also names its grader prompt's digest; a release run has neither field, so its key_id is as before."""
    if held_out_files(suite):
        fixtures(suite)  # A folder the loader rejects has no key either; the digest alone takes any bytes.
    value = {'suite': suite, 'evaluator': evaluator_digest(), 'fixtures': fixtures_digest(suite),
             'responder': responder, 'grader': grader}
    value |= {'bundle': bundle} if bundle is not None else {}
    return value | ({'mode': mode, 'grader_prompt': grader_prompt_digest()} if mode else {})


def key_id(value):
    return canonical_digest(value)[:16]


def new_record(value, cases, *, fri_sha=None, metrics=None, extra=None):
    """cases: {name: {"outcome", "reason"?, "elapsed_ms", "provider", "model", "tokens", "cost_micros"}}."""
    record = {'record': 1, 'key': value, 'key_id': key_id(value), 'run_id': uuid.uuid4().hex,
              'at': datetime.now(UTC).isoformat(timespec='seconds'),
              'fri_sha': fri_sha or os.getenv('FRI_RELEASE_SHA') or 'unknown', 'cases': cases}
    return record | ({'metrics': metrics} if metrics else {}) | (extra or {})


# --- grading helpers for the eval modules ---------------------------------------------------------------

def grader_for(chat, model, effort):
    """(model, effort, analyze keyword arguments) for a judge call: the run's grader when main set one, else
    the ChatGPT plan at the reply's model and effort, as before. Claude grading goes through analyze's own
    provider seam; provider_config only names the model, since route() would otherwise pick from its tier map."""
    grader = getattr(chat, 'grader', None) or {'provider': 'chatgpt', 'model': model, 'effort': effort}
    extra = {'provider': grader['provider']}
    if grader['provider'] == 'claude':
        extra['provider_config'] = {'claude_chat_model': grader['model']}
    return grader['model'], grader['effort'], extra


def outcomes(entries, responder, grader):
    """{name: record entry} from the (case, result) pairs an evaluation yielded.

    A grader entry (`x:grade`, `x_judge`) whose status isn't completed is unresolved, and so is the case it
    judged. A reply from a model other than the key's responder is unresolved too. Neither is ever a miss."""
    cases = {}
    for case, result in entries:
        name, status = case['name'], getattr(result, 'status', 'completed')
        judging = next((name[:-len(s)] for s in (':grade', '_judge') if name.endswith(s)), None)
        raw = {'provider': getattr(result, 'provider', None), 'model': getattr(result, 'model', None)}
        who = (grader if judging is not None else responder) or {}
        entry = {'outcome': 'fail' if case.get('passed') is False else 'pass',  # No check: nothing missed.
                 'elapsed_ms': getattr(result, 'elapsed_ms', None),
                 'provider': raw['provider'] or who.get('provider'), 'model': raw['model'] or who.get('model'),
                 'tokens': tokens(getattr(result, 'counters', None)),
                 'cost_micros': getattr(result, 'cost_micros', None)}
        if judging is not None and status != 'completed':
            entry |= {'outcome': 'unresolved', 'reason': 'grader_' + str(status)}
            # A judged suite's case passes only on its judge's verdict. A graded one (`:grade`) has its own checks.
            if name.endswith('_judge') and cases.get(judging, {}).get('outcome') == 'fail':
                cases[judging] |= {'outcome': 'unresolved', 'reason': entry['reason']}
        elif judging is None and (raw['provider'] not in (None, responder['provider'])
                                  or not same_model(raw['model'], responder['model'])):
            entry |= {'outcome': 'unresolved', 'reason': 'responder_mismatch'}
        cases[name] = entry
    return cases


def same_model(answered, asked):
    """An API may answer with a dated snapshot of the model asked for (`<asked>-20261101`): that is the same model."""
    return answered is None or answered == asked or answered.startswith(asked + '-') and answered[len(asked)+1:].isdigit()


def tokens(counters):
    counters = counters or {}
    values = [counters.get(k) for k in ('input_tokens', 'output_tokens')]
    return sum(v for v in values if isinstance(v, int)) if any(isinstance(v, int) for v in values) else None


def by_outcome(cases):
    """Case names by outcome, for the exit message."""
    return {kind: [n for n, c in cases.items() if c['outcome'] == kind] for kind in ('fail', 'unresolved')}


# --- history --------------------------------------------------------------------------------------------

def append(history_dir, record):
    """One line to <dir>/<key_id>.jsonl. Earlier lines are never rewritten."""
    if record['key_id'] != key_id(record['key']):
        raise ValueError('record key_id does not match its key')
    directory = Path(history_dir)
    directory.mkdir(parents=True, exist_ok=True)
    with open(directory / (record['key_id'] + '.jsonl'), 'a') as out:
        out.write(json.dumps(record, sort_keys=True, separators=(',', ':')) + '\n')


def load_history(history_dir, id_):
    path = Path(history_dir) / (id_ + '.jsonl')
    return [json.loads(line) for line in path.read_text().splitlines() if line.strip()] if path.exists() else []


def case_stats(runs):
    """{case: {"runs", "rate", "flaky", "stable"}}: pass rate over the last 10 resolved runs of each case."""
    stats = {}
    for name in {n for run in runs for n in run['cases']}:
        seen = [run['cases'][name]['outcome'] == 'pass' for run in runs
                if run['cases'].get(name, {}).get('outcome') in ('pass', 'fail')][-WINDOW:]
        rate = sum(seen) / len(seen) if seen else None
        stats[name] = {'runs': len(seen), 'rate': rate,
                       'flaky': len(seen) >= MIN_RUNS and rate < STABLE,
                       'stable': len(seen) >= MIN_RUNS and rate >= STABLE}
    return stats


# --- comparison -----------------------------------------------------------------------------------------

def score(run):
    """Pass count, scaled to every case when some are unresolved (an unresolved case is not a miss)."""
    outcomes_ = [c['outcome'] for c in run['cases'].values()]
    resolved = sum(o != 'unresolved' for o in outcomes_)
    return outcomes_.count('pass') * len(outcomes_) / resolved if resolved else None


def near_keys(history_dir, wanted):
    """Other keys on disk for this suite, with the fields that differ."""
    found = []
    for path in sorted(Path(history_dir).glob('*.jsonl')) if Path(history_dir).is_dir() else []:
        first = next((json.loads(line) for line in path.read_text().splitlines() if line.strip()), None)
        if first and first['key'].get('suite') == wanted['suite'] and path.stem != key_id(wanted):
            differs = [f for f in FIELDS if first['key'].get(f) != wanted.get(f)]
            found.append({'key_id': path.stem, 'differs': differs})
    return sorted(found, key=lambda k: len(k['differs']))


def grading(key_):
    return {f: key_.get(f, 'release' if f == 'mode' else None) for f in GRADING}


def refuse_mixed_grading(wanted, keys, baseline=False):
    """Records on one comparison must agree on mode, grader and grader prompt (a key with no mode is a release's)."""
    for other in keys:
        differs = [f for f, value in grading(other).items() if value != grading(wanted)[f]]
        if differs:
            raise ValueError(f'refusing to compare a candidate and a {"baseline" if baseline else "run"} that differ in '
                             f'{", ".join(differs)}')


def refuse_incomplete(runs):
    if any(run.get('incomplete') for run in runs):
        raise ValueError('refusing to compare: an incomplete run (stopped at its cap or before its last case) is no baseline')


def compare(candidate_runs, history_dir, vary=(), baseline_bundle=_UNSET, metrics=None):
    """Verdict on candidate runs (normally three) against history on the same key.

    Only `bundle` may be varied, and then the caller names the baseline's bundle digest (or None)."""
    if set(vary) - {'bundle'}:
        raise ValueError('only bundle may be varied, not ' + ', '.join(sorted(set(vary) - {'bundle'})))
    if 'bundle' in vary and baseline_bundle is _UNSET:
        raise ValueError('vary=("bundle",) needs baseline_bundle: the digest, or None for no bundle')
    if 'bundle' not in vary and baseline_bundle is not _UNSET:
        raise ValueError('baseline_bundle is only used with vary=("bundle",)')
    if candidate_runs:
        refuse_mixed_grading(candidate_runs[0]['key'], [r['key'] for r in candidate_runs])
    refuse_incomplete(candidate_runs)
    if not candidate_runs or len({r['key_id'] for r in candidate_runs}) != 1:
        raise ValueError('candidate runs must be non-empty and share one key')
    wanted = candidate_runs[0]['key']
    if 'bundle' in vary:
        wanted = {k: v for k, v in wanted.items() if k != 'bundle'} | (
            {'bundle': baseline_bundle} if baseline_bundle is not None else {})
    base_id = key_id(wanted)
    result = {'verdict': 'ok', 'reasons': [], 'candidate_key_id': candidate_runs[0]['key_id'],
              'baseline_key_id': base_id, 'varied': list(vary)}
    if 'bundle' in vary:
        result['bundles'] = {'candidate': candidate_runs[0]['key'].get('bundle'), 'baseline': baseline_bundle}
    history = load_history(history_dir, base_id)
    refuse_mixed_grading(wanted, [r['key'] for r in history], baseline=True)
    refuse_incomplete(history)
    if not history:
        result['verdict'] = 'no-baseline'
        result['reasons'] = [f'no history on key {base_id}']
        result['near_keys'] = near_keys(history_dir, wanted)
        for near in result['near_keys']:  # The baseline that would match but for how it was graded.
            if near['differs'] and set(near['differs']) <= set(GRADING) and (
                    wanted.get('mode') == 'dev' or 'mode' in near['differs']):
                raise ValueError(f'refusing to compare: key {near["key_id"]} differs in {", ".join(near["differs"])} '
                                 '(dev and release runs, or runs graded differently, never compare)')
        result['reasons'] += [f'key {k["key_id"]} differs in: {", ".join(k["differs"]) or "nothing"}'
                              for k in result['near_keys']]
        return result
    cells = [c['outcome'] for run in candidate_runs for c in run['cases'].values()]
    result['unresolved_rate'] = cells.count('unresolved') / len(cells) if cells else 0
    if result['unresolved_rate'] > MAX_UNRESOLVED:
        result['verdict'] = 'inconclusive'
        result['reasons'] = [f'{result["unresolved_rate"]:.0%} of candidate cases unresolved']
        return result
    reasons = result['reasons']
    stats = case_stats(history)
    result['flaky'] = sorted(n for n, s in stats.items() if s['flaky'])
    for name, s in sorted(stats.items()):
        misses = sum(run['cases'].get(name, {}).get('outcome') == 'fail' for run in candidate_runs)
        if s['stable'] and misses >= 2:
            reasons.append(f'case:{name} (stable at {s["rate"]:.0%}) failed in {misses} of {len(candidate_runs)} runs')
    past = [x for x in map(score, history) if x is not None]
    now = [x for x in map(score, candidate_runs) if x is not None]
    if past and now:
        mean = statistics.fmean(past)
        floor = mean - max(2 * (statistics.stdev(past) if len(past) > 1 else 0), 1)
        result['pass_count'] = {'candidate': statistics.fmean(now), 'history_mean': mean, 'floor': floor}
        if statistics.fmean(now) < floor:
            reasons.append(f'mean pass count {statistics.fmean(now):.1f} is below the history band ({floor:.1f})')
    result['metrics'] = {}
    for name, spec in (metric_specs(wanted['suite']) if metrics is None else metrics).items():
        past = [r['metrics'][name] for r in history if name in r.get('metrics', {})][-WINDOW:]
        now = [r['metrics'][name] for r in candidate_runs if name in r.get('metrics', {})]
        if not now:
            continue
        value, info = statistics.fmean(now), {'candidate': statistics.fmean(now), 'gated': len(past) >= MIN_RUNS}
        if info['gated']:
            mean = statistics.fmean(past)
            band = max(2 * statistics.stdev(past), spec.get('min_delta', 0))
            info |= {'history_mean': mean, 'band': band}
            bad = {'lower': value < mean - band, 'higher': value > mean + band,
                   'both': abs(value - mean) > band}[spec['direction']]
            if bad:
                reasons.append(f'metric:{name} {value:g} is outside {mean:g} ± {band:g} on the {spec["direction"]} side')
        result['metrics'][name] = info
    if reasons:
        result['verdict'] = 'regressed'
    return result
