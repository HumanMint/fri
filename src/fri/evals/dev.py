"""Dev eval mode (F-8): `python -m fri.fri_eval --dev`. The only place development spends money.

A dev run never touches the production controller, Fri's ChatGPT sign-in or any host but the Anthropic API:
it starts a throwaway controller from the pinned Gene on a fresh database, answers and grades on Claude through
`FRI_ANTHROPIC_KEY_FILE`, counts every call's cost, and appends one line to a spend ledger. Limits fail closed.
The key is read only by `claude_key()` and appears in no output, record or ledger line.
"""

import contextlib
import json
import os
import statistics
import sys
import tempfile
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import patch

import httpx

from .. import fri_agent_model, fri_chat
from ..fri_chat import claude_key
from ..subscription import SubscriptionError
from . import baselines

ANTHROPIC_HOST, CONTROLLER_HOST = 'api.anthropic.com', 'controller.dev'  # The only two hosts a dev run may reach.
DEFAULT_CASE_MICROS = 200_000  # A reply plus its grader on Claude Opus, rounded up, until a ledger has history.
UNKNOWN_CASES = 30  # A suite built inside evaluate() has no countable fixtures; assume this many.
LEDGER_ENV = 'FRI_DEV_LEDGER'
TRANSPORT = None  # Tests only: an httpx2 transport under the guard, in place of the SDK's real network.


def openai_credentials(environ):
    """Names (never values) of the OpenAI or ChatGPT credential variables in the environment: an OPENAI variable that
    carries a key, token, secret or file path, or the ChatGPT sign-in path. Fri's release fallback uses these; a dev
    run never may."""
    return sorted(name for name in environ if name.upper() == 'FRI_CHATGPT_AUTH' or (
        'OPENAI' in name.upper() and any(part in name.upper() for part in ('KEY', 'TOKEN', 'SECRET', 'FILE', 'PATH', 'AUTH'))))


@dataclass
class Options:
    ledger: str | None = None
    max_usd: float = 5
    month_cap: float = 50
    bundle: str | None = None


try:
    import httpx2  # The Anthropic SDK's own HTTP client: a second library the guard has to cover.
except ImportError:
    httpx2 = None


# --- ledger and limits ----------------------------------------------------------------------------------

def read_ledger(path):
    lines = []
    for number, line in enumerate(Path(path).read_text().splitlines() if Path(path).exists() else [], 1):
        if not line.strip():
            continue
        try:
            row = json.loads(line)
            row['at'], row['total_micros']  # noqa: B018 (shape check)
        except (ValueError, KeyError, TypeError):  # Skipping it could hide spend: stop instead.
            raise SystemExit(f'Dev ledger line {number} is unreadable; fix or move the ledger') from None
        lines.append(row)
    return lines


def case_count(suite):
    cases = baselines.fixtures(suite)
    return UNKNOWN_CASES if len(cases) == 1 and list(cases[0]) == ['source'] else len(cases)


def estimate(suite, cases, lines):
    """Cases × the median cost per case of this suite's complete ledger runs, else a conservative fixed default."""
    per_case = [row['total_micros'] / row['cases'] for row in lines
                if row.get('suite') == suite and row.get('complete') and row.get('cases')]
    return round(cases * (statistics.median(per_case) if per_case else DEFAULT_CASE_MICROS))


def month_total(lines, now):
    return sum(row['total_micros'] for row in lines if str(row['at'])[:7] == now.strftime('%Y-%m'))


def preflight(suite, options, ledger, now):
    lines, cases = read_ledger(ledger), case_count(suite)
    guess, cap = estimate(suite, cases, lines), round(options.max_usd * 1_000_000)
    if guess > cap:
        raise SystemExit(f'Dev eval refused: estimated ${guess/1e6:.2f} for {cases} {suite} cases is over '
                         f'--max-usd ${options.max_usd:g}')
    spent, month = month_total(lines, now), round(options.month_cap * 1_000_000)
    if spent + guess > month:
        raise SystemExit(f'Dev eval refused: ${spent/1e6:.2f} spent this month plus the ${guess/1e6:.2f} estimate '
                         f'is over the ${options.month_cap:g} monthly cap')
    return cases, guess, cap


# --- the run --------------------------------------------------------------------------------------------

class Dev:
    def __init__(self, options, suite, ledger, cases, cap, inner=None):
        self.options, self.suite, self.ledger, self.cases, self.cap = options, suite, ledger, cases, cap
        self.inner, self.run_id = inner, uuid.uuid4().hex
        self.total, self.calls, self.model = 0, 0, None
        self.violations, self.capped, self.unpriced = [], False, False
        self.url, self.client_args = 'http://' + CONTROLLER_HOST, {}

    def add(self, micros):
        self.calls += 1
        if micros is None:  # An unpriced model's spend can't be counted, so the run can't go on.
            self.unpriced = True
            self.violations.append('a call used a model with no price')
            return
        self.total += micros

    def check(self):
        if self.violations:
            raise SystemExit('Dev eval stopped: ' + '; '.join(dict.fromkeys(self.violations)))

    @property
    def reached(self):
        return self.total >= self.cap

    def record_fields(self):
        return {'run_id': self.run_id, 'mode': 'dev', **({'incomplete': True} if self.capped else {})}

    def finish(self):
        line = {'at': datetime.now(UTC).isoformat(timespec='seconds'), 'suite': self.suite,
                'bundle': self.options.bundle, 'run_id': self.run_id, 'total_micros': self.total,
                'calls': self.calls, 'model': self.model, 'cases': self.cases, 'complete': not self.capped}
        with open(self.ledger, 'a') as out:
            out.write(json.dumps(line, sort_keys=True) + '\n')


def guard_for(library, dev):
    """A transport of `library` (httpx or httpx2) that only lets Anthropic's API and the local controller through,
    and nothing to the API once the run's spend reached its cap. Wraps whatever transport the client would use."""
    class Blocked(library.ConnectError):
        """A request the dev run refused to send."""

    class Guard(library.AsyncBaseTransport):
        def __init__(self, inner):
            self.inner = inner

        async def handle_async_request(self, request):
            host = request.url.host
            if host == ANTHROPIC_HOST and request.url.scheme == 'https':
                if dev.reached:
                    dev.capped = True
                    raise Blocked('dev spend cap reached', request=request)
            elif host != CONTROLLER_HOST:
                dev.violations.append(f'a request to {host or "an unknown host"} was refused')
                raise Blocked('dev eval refuses this host', request=request)
            return await self.inner.handle_async_request(request)

        async def aclose(self):
            await self.inner.aclose()
    return Guard


class NoPlan:
    """Stands in for the ChatGPT sign-in: asking it for a token fails the run."""

    def __init__(self, dev):
        self.dev = dev

    def access_token(self):
        self.dev.violations.append('the ChatGPT plan was reached for')
        raise SubscriptionError('dev mode never uses the ChatGPT plan')


def start_controller(root):
    """(transport, base url) of a fresh controller from the pinned Gene on a new temporary database."""
    import secrets
    pair = json.loads((baselines.PACKAGE.parent.parent / 'docs' / 'integration-pair.json').read_text())
    sha = pair['verified_controller_commit']
    cache = Path(os.environ.get('FRI_OFFLINE_CACHE') or Path(os.environ.get('XDG_CACHE_HOME') or Path.home() / '.cache')
                 / 'fri-offline') / sha
    try:
        import gene  # noqa: F401 (already importable: integration or Gene's own venv)
    except ImportError:
        if not cache.joinpath('.ready').exists() or cache.joinpath('.ready').read_text().strip() != sha:
            raise SystemExit(f'Gene {sha} is not prepared; run scripts/offline-checks.sh setup') from None
        # Appended, so Fri's own packages win; Gene's venv only supplies what Fri's lacks (the controller's web stack).
        sys.path += [str(cache / 'src' / 'src'), *map(str, (cache / 'venv').glob('lib/python*/site-packages'))]
    from gene.api import create_app
    from gene.config import Settings
    token = secrets.token_hex(16)
    settings = Settings(Path(root) / 'controller.sqlite3', '1', '2', 'runtime-' + secrets.token_hex(16),
                        'worker-' + secrets.token_hex(16), 'deploy-' + secrets.token_hex(16),
                        workshop_channel_id='3', fri_token=token, agent_channels='4')
    return httpx.ASGITransport(app=create_app(settings)), token


@contextlib.contextmanager
def session(options, suite, *, provider, grader, claude_model=None):
    """Refuse unsafe starts, then yield the Dev for one run. Its ledger line is written however the run ends."""
    for name in ('GENE_CONTROLLER_URL', 'GENE_FRI_TOKEN'):
        if name in os.environ:
            raise SystemExit(f'--dev refuses to start with {name} set: it never uses a production controller')
    if names := openai_credentials(os.environ):
        raise SystemExit('--dev never uses OpenAI or the ChatGPT plan, and refuses to start with its credentials '
                         f'configured: unset {", ".join(names)}')
    if provider == 'chatgpt' or (grader or {}).get('provider') == 'chatgpt':
        raise SystemExit('--dev answers and grades on Claude only; the ChatGPT plan is never used')
    ledger = options.ledger or os.environ.get(LEDGER_ENV)
    if not ledger:
        raise SystemExit(f'--dev needs a spend ledger: pass --ledger PATH or set {LEDGER_ENV}')
    if 'FRI_ANTHROPIC_KEY_FILE' not in os.environ or not claude_key():
        raise SystemExit('--dev needs a Claude key file: set FRI_ANTHROPIC_KEY_FILE to a non-empty file')
    cases, guess, cap = preflight(suite, options, ledger, datetime.now(UTC))
    try:
        Path(ledger).parent.mkdir(parents=True, exist_ok=True)
        Path(ledger).touch()
    except OSError:
        raise SystemExit('--dev cannot write its spend ledger') from None
    dev = Dev(options, suite, ledger, cases, cap, TRANSPORT)
    dev.model = claude_model

    def guarded(library, real_init, inner):
        guard = guard_for(library, dev)

        def init(self, *args, transport=None, **kwargs):
            real_init(self, *args, transport=guard(inner or transport or library.AsyncHTTPTransport()), **kwargs)
        return init

    def counted(real):
        def price(*args, **kwargs):
            micros = real(*args, **kwargs)
            dev.add(micros)
            return micros
        return price
    print(f'dev eval: {suite}, about ${guess/1e6:.2f} estimated, stops at ${cap/1e6:.2f}', file=sys.stderr, flush=True)
    with tempfile.TemporaryDirectory(prefix='fri-dev-eval-') as root, contextlib.ExitStack() as stack:
        for library, inner in ((httpx, None), (httpx2, dev.inner)):  # The test transport stands in for the SDK's network.
            if library is not None:
                stack.enter_context(patch.object(library.AsyncClient, '__init__',
                                                 guarded(library, library.AsyncClient.__init__, inner)))
        stack.enter_context(patch.object(fri_chat, 'cost_micros', counted(fri_chat.cost_micros)))
        stack.enter_context(patch.object(fri_agent_model, 'cost_micros', counted(fri_agent_model.cost_micros)))
        stack.enter_context(patch.dict(os.environ, {'FRI_DATA': str(Path(root) / 'data')}))
        dev.client_args['transport'], token = start_controller(root)
        dev.headers = {'Authorization': 'Bearer ' + token}
        dev.plan = NoPlan(dev)
        try:
            yield dev
        finally:
            dev.finish()
            print(f'dev eval: {dev.calls} calls, ${dev.total/1e6:.4f} spent' + (', stopped at the cap' if dev.capped else ''),
                  file=sys.stderr, flush=True)
