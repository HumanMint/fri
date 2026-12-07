"""Fixed provider budgets and one-shot in-process send permits."""
import asyncio
from datetime import datetime, timezone

CAPS = {'claude': 100_000_000, 'openai': 50_000_000}


class OverBudget(Exception):
    pass


class BudgetUnavailable(Exception):
    pass


class PermitInvalid(Exception):
    pass


def month():
    return datetime.now(timezone.utc).strftime('%Y-%m')


def valid_month(value):
    if not isinstance(value, str) or len(value) != 7:
        return False
    try:
        return datetime.strptime(value, '%Y-%m').strftime('%Y-%m') == value
    except ValueError:
        return False


def validate(scope, attempt_id, amount, *, positive=False):
    if (not isinstance(scope, str) or scope not in CAPS or not isinstance(attempt_id, str)
            or not attempt_id or type(amount) is not int or amount < int(positive)):
        raise ValueError('invalid budget input')


class Reservation:
    def __init__(self, ledger, scope, attempt_id, ceiling, issued_month, used):
        self._ledger, self._scope, self._attempt = ledger, scope, attempt_id
        self._ceiling, self._month, self._open = ceiling, issued_month, True
        self._checked = False
        self.used_before_micros = used

    def authorize_send(self, required_micros):
        if type(required_micros) is not int or required_micros <= 0:
            raise ValueError('invalid ceiling')
        if not self._open or self._checked:
            raise PermitInvalid('permit already consumed')
        self._checked = True
        if month() != self._month or required_micros > self._ceiling:
            raise PermitInvalid('permit cannot authorize this send')
        self._open = False

    async def release_proven_unsent(self):
        if not self._open:
            raise PermitInvalid('permit already consumed')
        self._open = False
        await asyncio.to_thread(self._ledger.release, self._scope, self._attempt)


class Budget:
    def __init__(self, ledger):
        self._ledger = ledger

    async def reserve(self, scope, attempt_id, ceiling_micros):
        validate(scope, attempt_id, ceiling_micros, positive=True)
        issued = month()
        used = await asyncio.to_thread(self._ledger.reserve, scope, attempt_id, ceiling_micros, issued)
        return Reservation(self._ledger, scope, attempt_id, ceiling_micros, issued, used)

    async def settle_verified(self, scope, attempt_id, actual_micros, *, billed_month):
        validate(scope, attempt_id, actual_micros)
        if billed_month is not None and not valid_month(billed_month):
            raise ValueError('invalid billing month')
        await asyncio.to_thread(self._ledger.settle, scope, attempt_id, actual_micros, billed_month)
