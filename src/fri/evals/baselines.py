"""Eval fixtures, keys, records and grading helpers."""


import hashlib
import json
import os
import uuid
from datetime import UTC, datetime
from pathlib import Path

PACKAGE = Path(__file__).resolve().parent.parent


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(',', ':'))


def canonical_digest(value):
    return hashlib.sha256(canonical(value).encode()).hexdigest()


# --- fixtures -------------------------------------------------------------------------------------------

# Every suite, by (module, function that returns its cases). Cases with no function are built inside their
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


def fixtures(suite):
    """The suite's cases as plain JSON-able data (tuples become lists)."""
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
    return canonical_digest(fixtures(suite))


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
