"""One metered gateway reply from a fresh, isolated Lab Chat."""

import json
import os
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from .dev import (
    ANTHROPIC_HOST,
    Dev,
    Options,
    ceiling,
    guard_for,
    httpx2,
    month_total,
    open_ledger,
    parse_ledger,
    priced,
)

URL = f'https://{ANTHROPIC_HOST}'
SUITE = 'lab-reply'


@dataclass(frozen=True)
class LabReplyReceipt:
    run_id: str
    model: str
    cost_micros: int
    month_total_micros: int


class LabReplyBudget:
    def __init__(self, dev):
        self.dev = dev
        self.key = None
        self.receipt = None

    def claim(self):
        """Consume the single attempt before any SDK work, even on failure or cancellation."""
        key, self.key = self.key, None
        return key if self.available() else None

    def available(self):
        now = datetime.now(UTC)
        handle = self.dev.handle
        return handle is not None and not handle.closed and (now.year, now.month) == self.dev.month

    def covers(self, request):
        packet = httpx2.Request('POST', URL + '/v1/messages', json={**request, 'stream': True})
        limit = ceiling(packet)
        return self.available() and limit is not None and limit <= self.dev.cap

    def sdk_args(self):
        budget = self
        dev = self.dev

        class LabTransport(guard_for(httpx2, dev)):
            async def handle_async_request(self, request):
                if (dev.dispatched or not budget.available() or request.method != 'POST'
                        or request.url.scheme != 'https' or request.url.host != ANTHROPIC_HOST
                        or request.url.port not in (443, None) or request.url.path != '/v1/messages'):
                    raise httpx2.ConnectError('Lab reply refuses this request', request=request)
                body = json.loads(request.content)
                if body.get('stream') is not True or 'tools' in body or 'fallbacks' in body:
                    raise httpx2.ConnectError('Lab reply requires a plain Claude stream', request=request)
                return await super().handle_async_request(request)

        transport = LabTransport(httpx2.AsyncHTTPTransport(trust_env=False))
        return {'base_url': URL, 'open_telemetry': {'traces': False, 'propagation': False},
                'http_client': httpx2.AsyncClient(transport=transport, trust_env=False)}

    def completed(self, model):
        if priced(model) and self.dev.dispatched == self.dev.resolved == self.dev.calls == 1:
            self.dev.finished = True
            self.dev.model = model


@contextmanager
def bind_lab_reply(chat, *, ledger, key_file, max_usd=5):
    """Bind only this Chat, before gateway startup. Read its receipt after the ledger closes."""
    if chat.lab_reply_budget is not None:
        raise ValueError('Lab reply budget is already bound')
    dev = Dev(Options(ledger=ledger, max_usd=max_usd), SUITE)
    budget = chat.lab_reply_budget = LabReplyBudget(dev)
    if type(max_usd) not in (int, float) or not 0 < max_usd <= 5:
        raise ValueError('Lab reply cap must be above $0 and at most $5')
    if httpx2 is None or 'ANTHROPIC_CUSTOM_HEADERS' in os.environ:
        raise ValueError('Lab reply needs the Claude transport without custom headers')
    if not ledger or not key_file:
        raise ValueError('Lab reply requires an explicit ledger and development key file')
    ledger_path, key_path = Path(ledger), Path(key_file)
    if ledger_path.resolve() == key_path.resolve() or (
            ledger_path.exists() and key_path.exists() and ledger_path.samefile(key_path)):
        raise ValueError('Lab reply needs distinct ledger and key files')
    try:
        key = key_path.read_text(encoding='utf-8').strip()
    except (OSError, UnicodeDecodeError):
        raise ValueError('Lab reply could not read the development key') from None
    if not key or any(ch.isspace() or not ch.isprintable() for ch in key):
        raise ValueError('Lab reply development key is invalid')

    handle, data = open_ledger(ledger)
    with handle:
        dev.handle, dev.tail, dev.cases = handle, data[-1:], 1
        rows = parse_ledger(data)
        now = datetime.now(UTC)
        dev.cap = min(round(max_usd * 1_000_000), 50_000_000 - month_total(rows, now))
        if dev.cap <= 0:
            raise ValueError('Lab reply has no development budget remaining')
        dev.reserve(now)
        try:
            budget.key = key
            yield budget
        finally:
            budget.key = None
            if dev.finish() and dev.finished and not dev.degraded and not dev.violations:
                budget.receipt = LabReplyReceipt(dev.run_id, dev.model, dev.total, month_total(rows, now) + dev.total)
            dev.handle = None
