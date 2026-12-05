"""Dev eval mode (F-8): `python -m fri.fri_eval --dev`. The only place development spends money.

A dev run never touches the production controller, Fri's ChatGPT sign-in or any host but the Anthropic API:
it starts a throwaway controller from the pinned Gene on a fresh database, answers and grades on Claude through
`FRI_ANTHROPIC_KEY_FILE`, counts every call's cost, and appends one line to a spend ledger. Limits fail closed.
The key is read only by `claude_key()` and appears in no output, record or ledger line.
"""

import contextlib
import fcntl
import json
import math
import os
import signal
import statistics
import sys
import tempfile
import urllib.request
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import patch

import httpx

from .. import fri_agent_model, fri_chat
from ..fri_chat import claude_key
from ..fri_provider import PRICES, cost_micros
from ..subscription import SubscriptionError
from . import baselines

try:
    import httpx2  # The Anthropic SDK's own HTTP client: a second library the guard has to cover.
except ImportError:
    httpx2 = None

ANTHROPIC_HOST, CONTROLLER_HOST = 'api.anthropic.com', 'controller.dev'  # The only two hosts a dev run may reach.
DEFAULT_CASE_MICROS = 200_000  # A reply plus its grader on Claude Opus, rounded up, until a ledger has history.
UNKNOWN_CASES = 30  # A suite built inside evaluate() has no countable fixtures; assume this many.
LEDGER_ENV = 'FRI_DEV_LEDGER'
MAX_LIMIT_USD = 1e9  # Far above any real budget, and small enough to convert to micro-dollars exactly.
TRANSPORT = None  # Tests only: an httpx2 transport under the guard, in place of the SDK's real network.
# Every suite but `continuity`, which reaches Claude's server-side search (a per-search fee this ledger doesn't meter).
DEV_SUITES = ('voice', 'controls', 'diagnosis', 'settings', 'pronouns', 'foundation', 'endings', 'images',
              'image-sharing', 'image-sharing-detailed', 'requests', 'loops', 'times', 'memory', 'recall', 'stills',
              'sass', 'friend', 'model-text', 'skill-recap')
USAGE_KEYS = {'input_tokens': 'fresh', 'output_tokens': 'output', 'cache_read_input_tokens': 'read',
              'cache_creation_input_tokens': 'written'}


def openai_credentials(environ):
    """Names (never values) of the credential variables a dev run must not start with: any ChatGPT variable, and an
    OPENAI variable that carries a key, token, secret, file, path or auth. Fri's fallbacks use these; a dev run never may."""
    return sorted(name for name in environ if 'CHATGPT' in name.upper() or (
        'OPENAI' in name.upper() and any(part in name.upper() for part in ('KEY', 'TOKEN', 'SECRET', 'FILE', 'PATH', 'AUTH'))))


@dataclass
class Options:
    ledger: str | None = None
    max_usd: float = 5
    month_cap: float = 50
    bundle: str | None = None


# --- ledger and limits ----------------------------------------------------------------------------------

def whole(value, minimum):
    return type(value) is int and value >= minimum


def parse_ledger(data):
    """The ledger's rows, or a refusal: a row that is wrong in any way could hide spend, so none is skipped.
    A run is a `reserve` row (its cap, written before its first call) and, once it could be priced, a `settle` row."""
    try:
        text = data.decode('utf-8')
    except UnicodeDecodeError:
        raise SystemExit('Dev ledger is not readable text; fix or move it') from None
    rows, reserved, settled = [], set(), set()
    for number, line in enumerate(text.splitlines(), 1):
        if not line.strip():
            continue
        try:
            row = json.loads(line)
            at, run_id, kind = datetime.fromisoformat(row['at']), row['run_id'], row['kind']
            if at.tzinfo is None or not isinstance(run_id, str) or kind not in ('reserve', 'settle'):
                raise ValueError
            if kind == 'reserve' and (not whole(row['reserved_micros'], 0) or run_id in reserved):
                raise ValueError
            if kind == 'settle' and (not whole(row['total_micros'], 0) or ('cases' in row and not whole(row['cases'], 1))
                                     or run_id not in reserved or run_id in settled):
                raise ValueError
        except (ValueError, KeyError, TypeError):
            raise SystemExit(f'Dev ledger line {number} is unreadable or invalid; the earlier lines are intact. '
                             'Fix that line or move the ledger') from None
        (reserved if kind == 'reserve' else settled).add(run_id)
        rows.append({**row, 'at': at})
    return rows


def case_count(suite):
    cases = baselines.fixtures(suite)
    return UNKNOWN_CASES if len(cases) == 1 and list(cases[0]) == ['source'] else len(cases)


def estimate(suite, cases, rows):
    """Cases × the median cost per case of this suite's complete runs that made a call, else a fixed default."""
    per_case = [row['total_micros'] / row['cases'] for row in rows if row['kind'] == 'settle' and row.get('suite') == suite and
                row.get('complete') is True and whole(row.get('calls'), 1) and row.get('cases')]
    return round(cases * (statistics.median(per_case) if per_case else DEFAULT_CASE_MICROS))


def month_total(rows, now):
    """This UTC month's spend: each run at its settled cost, or at its reserved cap while it has no settling row."""
    settled = {row['run_id']: row['total_micros'] for row in rows if row['kind'] == 'settle'}
    return sum(settled.get(row['run_id'], row['reserved_micros']) for row in rows if row['kind'] == 'reserve'
               and (row['at'].astimezone(UTC).year, row['at'].astimezone(UTC).month) == (now.year, now.month))


def preflight(suite, options, rows, now):
    for name in ('max_usd', 'month_cap'):
        if not (isinstance(getattr(options, name), (int, float)) and math.isfinite(getattr(options, name))
                and 0 < getattr(options, name) <= MAX_LIMIT_USD):
            raise SystemExit(f'--{name.replace("_", "-")} must be a number above 0 and at most {MAX_LIMIT_USD:g}')
    cases = case_count(suite)
    guess, cap = estimate(suite, cases, rows), round(options.max_usd * 1_000_000)
    if guess > cap:
        raise SystemExit(f'Dev eval refused: estimated ${guess/1e6:.2f} for {cases} {suite} cases is over '
                         f'--max-usd ${options.max_usd:g}')
    spent, month = month_total(rows, now), round(options.month_cap * 1_000_000)
    if spent + guess > month:
        raise SystemExit(f'Dev eval refused: ${spent/1e6:.2f} spent this month plus the ${guess/1e6:.2f} estimate '
                         f'is over the ${options.month_cap:g} monthly cap')
    return cases, guess, min(cap, month - spent)  # The run may not spend the month's cap away either.


def open_ledger(path):
    """The ledger opened for append and locked for the whole run, so two runs can't claim the same allowance."""
    parent = Path(path).parent
    made = [directory for directory in (parent, *parent.parents) if not directory.exists()]
    try:
        parent.mkdir(parents=True, exist_ok=True)
        handle = open(path, 'a+b')
        for directory in {parent, *(created.parent for created in made)}:  # The new names must outlive a crash too.
            fd = os.open(directory, os.O_RDONLY)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)
    except OSError:
        raise SystemExit('--dev cannot open its spend ledger for append') from None
    try:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        handle.seek(0)
        return handle, handle.read()
    except OSError:
        handle.close()
        raise SystemExit('--dev cannot lock or read its spend ledger: another dev run may hold it') from None


def priced(model):
    """The PRICES entry for a model or a dated snapshot of it, else None."""
    return next((known for known in PRICES if baselines.same_model(model, known)), None)


# --- the run --------------------------------------------------------------------------------------------

class Dev:
    def __init__(self, options, suite, inner=None):
        self.options, self.suite, self.inner, self.run_id = options, suite, inner, uuid.uuid4().hex
        self.cases, self.cap, self.total, self.calls, self.model = None, math.inf, 0, 0, None
        self.violations, self.capped, self.finished, self.unpriced, self.degraded = [], False, False, False, False
        self.url, self.client_args, self.controller = 'http://' + CONTROLLER_HOST, {}, None
        self.handle, self.tail, self.month = None, b'', None
        self.dispatched, self.resolved, self.outstanding = 0, 0, 0  # Calls sent, calls priced in full, ceilings still unpriced.

    def require_priced(self, *models):
        for model in models:
            if not model or priced(model) is None:
                raise SystemExit(f'Dev eval refused: no price is known for model {model or "(none)"}')

    def lose(self, reason):
        """A call whose cost can't be established: stop the run before its next call, and leave the reservation standing."""
        self.violations.append(reason)
        self.unpriced = True

    def settle(self, model, usage, final, ceiling):
        """One response's cost, once: whatever usage its stream showed, even if the stream then failed. Only a stream
        read to its end, with whole integer usage, counts as resolved: the run may refund its reservation on those alone."""
        self.calls += 1
        self.outstanding -= ceiling
        known = priced(model) if model else None
        if known is None:
            self.lose('a response used a model with no known price' if model else
                      'a response showed no usage, so its cost could not be established')
            return
        self.total += cost_micros(known, usage.get('fresh', 0), usage.get('output', 0), usage.get('read', 0),
                                  usage.get('written', 0)) or 0
        if final:
            self.resolved += 1
        else:
            self.lose('a response stream ended before its end or without whole usage, so its cost may be incomplete')

    def check(self):
        if self.violations:
            raise SystemExit('Dev eval stopped: ' + '; '.join(dict.fromkeys(self.violations)))

    def record_fields(self):
        return {'run_id': self.run_id, 'mode': 'dev', **({'incomplete': True} if self.capped or not self.finished else {})}

    def write(self, row):
        """One ledger row, fsynced; a valid last row with no final newline gets one first."""
        prefix = b'\n' if self.tail and not self.tail.endswith(b'\n') else b''
        self.handle.write(prefix + json.dumps(row, sort_keys=True).encode() + b'\n')
        self.handle.flush()
        os.fsync(self.handle.fileno())
        self.tail = b'\n'

    def reserve(self):
        """No durable row, no spend: the run's cap is on disk before its first call."""
        now = datetime.now(UTC)
        self.month = now.year, now.month
        try:
            self.write({'at': now.isoformat(timespec='seconds'), 'kind': 'reserve', 'run_id': self.run_id,
                        'suite': self.suite, 'bundle': self.options.bundle, 'reserved_micros': self.cap})
        except OSError:
            raise SystemExit('--dev cannot write its reservation row to the spend ledger; nothing was sent') from None

    def finish(self):
        """The settling row, only when every call was priced and the write succeeds; otherwise the reservation stands."""
        if self.unpriced or self.dispatched != self.resolved:  # A call still pending at exit is unpriced too.
            print('dev eval: a call could not be priced; its reservation stays counted this month', file=sys.stderr, flush=True)
            return
        now = datetime.now(UTC)
        if (now.year, now.month) != self.month:  # A refund belongs to the reservation's month only.
            print('dev eval: the UTC month changed during the run; its reservation stays counted', file=sys.stderr, flush=True)
            return
        try:
            self.write({'at': now.isoformat(timespec='seconds'), 'kind': 'settle', 'suite': self.suite,
                        'bundle': self.options.bundle, 'run_id': self.run_id, 'total_micros': self.total,
                        'calls': self.calls, 'model': self.model, 'cases': self.cases,
                        'complete': self.finished and not self.capped and not self.violations and not self.degraded
                        and self.calls > 0})
        except OSError:
            print('dev eval: the settling row could not be written; its reservation stays counted this month',
                  file=sys.stderr, flush=True)


def ceiling(request):
    """The most a request can cost, in micro-dollars, or None if it can't be worked out. A token is never shorter than
    one byte of the body, so the body's length prices the input, at the dearest rate it could be billed (cache writes);
    the output is priced at `max_tokens`."""
    try:
        sent = json.loads(request.content)
        price_in, price_out, price_read, price_write = PRICES[priced(sent['model'])]
        if not whole(sent['max_tokens'], 1):
            return None
        return math.ceil(len(request.content) * max(price_in, price_read, price_write) + sent['max_tokens'] * price_out)
    except (ValueError, KeyError, TypeError, AttributeError, RuntimeError):  # A body not read, a model with no price.
        return None


def guard_for(library, dev):
    """A transport of `library` (httpx or httpx2) that lets only Anthropic's API through, the controller too when the
    wrapped transport is the controller's own, refuses everything after any violation and the API once the run's spend
    reached its cap, and meters each API response's usage as its stream passes."""
    class Blocked(library.ConnectError):
        """A request the dev run refused to send."""

    class Metered(library.AsyncByteStream):
        def __init__(self, inner, ceiling):
            self.inner, self.ceiling, self.model, self.usage, self.buffer, self.data, self.done = inner, ceiling, None, {}, b'', [], False
            self.seen = set()  # What a complete call showed: the input counters, the final output count, the stop.
            self.broken = False  # A bare CR line end or a malformed counter: the meter can't vouch for the usage.

        def scan(self, chunk):
            """Whole SSE events, as the SDK reads them: `data:` lines joined with a newline up to a blank line."""
            *lines, self.buffer = (self.buffer + chunk).split(b'\n')
            for line in (line.removesuffix(b'\r') for line in lines):
                self.broken |= b'\r' in line  # A bare CR also ends an SSE line; the meter splits on LF only.
                if line.startswith(b'data:'):
                    self.data.append(line[5:].removeprefix(b' '))
                elif not line and self.data:
                    self.event(b'\n'.join(self.data))
                    self.data = []

        def event(self, data):
            try:
                event = json.loads(data)
                kind, body = event.get('type'), event.get('message') or event
                if kind in ('message_start', 'message_delta'):
                    self.model = body.get('model') or self.model
                    counters = {k: v for k, v in (body.get('usage') or {}).items() if k in USAGE_KEYS and v is not None}
                    self.broken |= not all(whole(v, 0) for v in counters.values())
                    shown = {USAGE_KEYS[k]: v for k, v in counters.items() if whole(v, 0)}
                    self.usage |= shown
                    self.seen |= {kind + ':' + key for key in shown}
                self.seen.add(kind)
            except (ValueError, AttributeError):
                pass

        def settle(self):
            if not self.done:
                self.done = True
                final = {'message_start:fresh', 'message_delta:output', 'message_stop'} <= self.seen and not self.broken
                dev.settle(self.model if self.usage else None, self.usage, final, self.ceiling)

        async def __aiter__(self):
            try:
                async for chunk in self.inner:
                    self.scan(chunk)
                    yield chunk
            finally:
                self.settle()

        async def aclose(self):
            try:
                await self.inner.aclose()
            finally:
                self.settle()

    class Guard(library.AsyncBaseTransport):
        def __init__(self, inner):
            self.inner = inner

        async def handle_async_request(self, request):
            host = request.url.host
            if dev.violations:
                raise Blocked('dev eval stopped', request=request)
            api = host == ANTHROPIC_HOST and request.url.scheme == 'https'
            if api:
                limit, now = ceiling(request), datetime.now(UTC)  # The month is read last, just before sending.
                if (now.year, now.month) != dev.month:  # The reservation counts in its own month only.
                    dev.lose('the UTC month changed since this run reserved its cap')
                elif limit is None:
                    dev.lose('a request arrived whose cost ceiling could not be worked out')
                elif dev.total + dev.outstanding + limit > dev.cap:  # Spend can't pass the reservation: this call might.
                    dev.capped = True
                    raise Blocked('dev spend cap reached', request=request)
                if dev.violations:
                    raise Blocked('dev eval stopped', request=request)
            if not api and not (host == CONTROLLER_HOST and self.inner is dev.controller):
                dev.violations.append(f'a request to {host or "an unknown host"} was refused')
                raise Blocked('dev eval refuses this host', request=request)
            if api:
                request.headers['accept-encoding'] = 'identity'  # The meter reads the wire bytes: they must be plain SSE.
            if api:
                dev.dispatched, dev.outstanding = dev.dispatched + 1, dev.outstanding + limit
            try:
                response = await self.inner.handle_async_request(request)
            except BaseException:  # Cancelled, terminated or cut off after sending: it may have been billed unseen.
                if api:
                    dev.lose('a request ended without a response, so its cost could not be established')
                raise
            if api and response.status_code != 200:  # An error response bills nothing: resolved with no usage.
                dev.degraded = True
                dev.resolved, dev.outstanding = dev.resolved + 1, dev.outstanding - limit
            if api and response.status_code == 200:
                if hasattr(response, '_content'):  # Already read: its stream can't be metered.
                    dev.lose('a response arrived unmetered, so its cost could not be established')
                    raise Blocked('dev eval cannot meter this response', request=request)
                if response.headers.get('content-encoding', 'identity').lower() != 'identity':
                    dev.lose('a response arrived compressed, so its cost could not be established')
                response.stream = Metered(response.stream, limit)
            return response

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
    """(transport, token) of a fresh controller from the pinned Gene, on a new temporary database."""
    import secrets
    pair = json.loads((baselines.PACKAGE.parent.parent / 'docs' / 'integration-pair.json').read_text())
    sha = pair['verified_controller_commit']
    cache = Path(os.environ.get('FRI_OFFLINE_CACHE') or Path(os.environ.get('XDG_CACHE_HOME') or Path.home() / '.cache')
                 / 'fri-offline') / sha
    try:
        import gene
    except ImportError:
        if not cache.joinpath('.ready').exists() or cache.joinpath('.ready').read_text().strip() != sha:
            raise SystemExit(f'Gene {sha} is not prepared; run scripts/offline-checks.sh setup') from None
        # Appended, so Fri's own packages win; Gene's venv only supplies what Fri's lacks (the controller's web stack).
        sys.path += [str(cache / 'src' / 'src'), *map(str, (cache / 'venv').glob('lib/python*/site-packages'))]
        import gene
    if sha not in Path(getattr(gene, '__file__', None) or '/').resolve().parts:  # Prepared copies live in <sha>/.
        raise SystemExit(f'The importable Gene is not the pinned checkout {sha}; run from the offline-checks environment')
    from gene.api import create_app
    from gene.config import Settings
    token = secrets.token_hex(16)
    settings = Settings(Path(root) / 'controller.sqlite3', '1', '2', 'runtime-' + secrets.token_hex(16),
                        'worker-' + secrets.token_hex(16), 'deploy-' + secrets.token_hex(16),
                        workshop_channel_id='3', fri_token=token, agent_channels='4')
    return httpx.ASGITransport(app=create_app(settings)), token


def terminated(signum, frame):
    raise SystemExit('Dev eval stopped: terminated')  # Unwinds to the normal path, which writes the ledger line.


@contextlib.contextmanager
def session(options, suite, *, provider, grader, claude_model=None, record=None):
    """Refuse unsafe starts, then yield the Dev for one run. Its ledger line is written however the run ends."""
    for name in ('GENE_CONTROLLER_URL', 'GENE_FRI_TOKEN'):
        if name in os.environ:
            raise SystemExit(f'--dev refuses to start with {name} set: it never uses a production controller')
    if names := openai_credentials(os.environ):
        raise SystemExit('--dev never uses OpenAI or the ChatGPT plan, and refuses to start with its credentials '
                         f'configured: unset {", ".join(names)}')
    if proxies := sorted(s for s, url in urllib.request.getproxies().items() if url and s in ('http', 'https', 'all')):
        # The client libraries read these (stdlib getproxies) and mount them ahead of the guarded transport,
        # so a proxied call would skip the meter.
        raise SystemExit(f'--dev refuses to start with a proxy configured ({", ".join(proxies)}): unset it')
    if provider == 'chatgpt' or (grader or {}).get('provider') == 'chatgpt':
        raise SystemExit('--dev answers and grades on Claude only; the ChatGPT plan is never used')
    if suite not in DEV_SUITES:
        raise SystemExit(f'--dev does not run the {suite} suite: it reaches web search, whose fees the ledger does not meter')
    ledger = options.ledger or os.environ.get(LEDGER_ENV)
    if not ledger:
        raise SystemExit(f'--dev needs a spend ledger: pass --ledger PATH or set {LEDGER_ENV}')
    key = claude_key() if 'FRI_ANTHROPIC_KEY_FILE' in os.environ else None
    if not key:
        raise SystemExit('--dev needs a Claude key file: set FRI_ANTHROPIC_KEY_FILE to a non-empty file')
    if any(ch.isspace() or not ch.isprintable() for ch in key):  # It would end up in an HTTP header error, and so the SDK's log.
        raise SystemExit('--dev refuses a Claude key file whose text holds whitespace or control characters')
    if record and Path(record).resolve() == Path(ledger).resolve():
        raise SystemExit('--record and the spend ledger are the same file')
    dev = Dev(options, suite, TRANSPORT)
    dev.model = claude_model

    def guarded(library, real_init, inner):
        guard = guard_for(library, dev)

        def init(self, *args, transport=None, **kwargs):
            real_init(self, *args, transport=guard(inner or transport or library.AsyncHTTPTransport()), **kwargs)
        return init
    with tempfile.TemporaryDirectory(prefix='fri-dev-eval-') as root, contextlib.ExitStack() as stack:
        for library, inner in ((httpx, None), (httpx2, dev.inner)):  # The test transport stands in for the SDK's network.
            if library is not None:
                stack.enter_context(patch.object(library.AsyncClient, '__init__',
                                                 guarded(library, library.AsyncClient.__init__, inner)))
        stack.enter_context(patch.dict(os.environ, {'FRI_DATA': str(Path(root) / 'data')}))
        # The checked key, not the file again: it can't be swapped mid-start (the evaluator's own presence checks too).
        for module in (fri_chat, fri_agent_model, *filter(None, [sys.modules.get('fri.fri_eval')])):
            stack.enter_context(patch.object(module, 'claude_key', lambda: key))
        if httpx2 is not None:  # The grader catches the SDK's own transport errors in dev runs only.
            stack.enter_context(patch.object(fri_agent_model, 'EXTRA_HTTP_ERRORS', (httpx2.HTTPError,)))
        dev.controller, token = start_controller(root)  # Before the ledger exists: a failed start leaves nothing.
        dev.client_args['transport'] = dev.controller
        dev.headers, dev.plan = {'Authorization': 'Bearer ' + token}, NoPlan(dev)
        dev.handle, data = open_ledger(ledger)  # Locked until the run's line is written.
        stack.callback(dev.handle.close)
        if record and Path(record).exists() and os.path.samefile(record, ledger):
            raise SystemExit('--record and the spend ledger are the same file')
        dev.tail = data[-1:]
        dev.cases, guess, dev.cap = preflight(suite, options, parse_ledger(data), datetime.now(UTC))
        dev.reserve()
        try:
            stack.callback(signal.signal, signal.SIGTERM, signal.signal(signal.SIGTERM, terminated))
        except ValueError:  # Not the main thread: no handler to install.
            pass
        print(f'dev eval: {suite}, about ${guess/1e6:.2f} estimated, stops at ${dev.cap/1e6:.2f}', file=sys.stderr, flush=True)
        try:
            yield dev
        finally:
            dev.finish()
            print(f'dev eval: {dev.calls} calls, ${dev.total/1e6:.4f} spent' + (', stopped at the cap' if dev.capped else ''),
                  file=sys.stderr, flush=True)
