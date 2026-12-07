"""Durable, conservative accounting for the fixed provider billing slots."""
import sqlite3

from fri.kernel import budget as facade
from fri.kernel.budget import CAPS, BudgetUnavailable, OverBudget, PermitInvalid, valid_month


class ProviderBudget:
    def __init__(self, store):
        self.store = store
        with store.connection() as db:
            db.execute('CREATE TABLE IF NOT EXISTS provider_budget_opening ('
                       'scope TEXT PRIMARY KEY, month TEXT NOT NULL, amount INTEGER NOT NULL, '
                       'exclusive INTEGER NOT NULL, stopped INTEGER NOT NULL DEFAULT 0)')
            db.execute('CREATE TABLE IF NOT EXISTS provider_budget_attempt ('
                       'attempt_id TEXT PRIMARY KEY, scope TEXT NOT NULL, month TEXT NOT NULL, '
                       'ceiling INTEGER NOT NULL, state TEXT NOT NULL, actual TEXT, billed_month TEXT)')

    def reserve(self, scope, attempt_id, ceiling, month):
        try:
            with self.store.connection() as db:
                db.execute('BEGIN IMMEDIATE')
                anchor = db.execute('SELECT * FROM provider_budget_opening WHERE scope=?', (scope,)).fetchone()
                if (not anchor or not valid_month(anchor['month']) or anchor['month'] > month
                        or type(anchor['amount']) is not int or anchor['amount'] < 0
                        or anchor['exclusive'] != 1 or anchor['stopped'] != 0):
                    raise BudgetUnavailable('untrusted opening or stopped scope')
                if db.execute('SELECT 1 FROM provider_budget_attempt WHERE attempt_id=?', (attempt_id,)).fetchone():
                    raise PermitInvalid('attempt already recorded')
                used = anchor['amount'] if anchor['month'] == month else 0
                used += db.execute("SELECT COALESCE(SUM(CASE WHEN state='pending' THEN COALESCE(actual, ceiling) "
                                   "WHEN state='settled' AND billed_month=? THEN actual ELSE 0 END), 0) "
                                   'FROM provider_budget_attempt WHERE scope=?', (month, scope)).fetchone()[0]
                if used + ceiling > CAPS[scope]:
                    raise OverBudget('monthly cap exceeded')
                db.execute('INSERT INTO provider_budget_attempt VALUES (?,?,?,?,?,?,?)',
                           (attempt_id, scope, month, ceiling, 'pending', None, None))
                return used
        except sqlite3.Error as exc:
            raise BudgetUnavailable('budget ledger failed') from exc

    def release(self, scope, attempt_id):
        try:
            with self.store.connection() as db:
                db.execute('BEGIN IMMEDIATE')
                changed = db.execute("UPDATE provider_budget_attempt SET state='released' "
                                     "WHERE scope=? AND attempt_id=? AND state='pending' AND actual IS NULL",
                                     (scope, attempt_id)).rowcount
                if changed != 1:
                    raise PermitInvalid('attempt cannot be released')
        except sqlite3.Error as exc:
            raise BudgetUnavailable('budget ledger failed') from exc

    def settle(self, scope, attempt_id, actual, billed_month):
        try:
            with self.store.connection() as db:
                db.execute('BEGIN IMMEDIATE')
                row = db.execute('SELECT * FROM provider_budget_attempt WHERE attempt_id=?', (attempt_id,)).fetchone()
                if not row or row['scope'] != scope or row['state'] == 'released':
                    raise PermitInvalid('unknown or released attempt')
                if row['state'] == 'settled':
                    if row['actual'] != str(actual) or billed_month not in (None, row['billed_month']):
                        raise PermitInvalid('conflicting settlement')
                    return
                if row['state'] != 'pending':
                    raise PermitInvalid('invalid attempt state')
                if row['actual'] is not None and row['actual'] != str(actual):
                    raise PermitInvalid('conflicting settlement')
                if billed_month is not None and not row['month'] <= billed_month <= facade.month():
                    raise PermitInvalid('billing month outside attempt lifetime')
                db.execute('UPDATE provider_budget_attempt SET state=?, actual=?, billed_month=? WHERE attempt_id=?',
                           ('settled' if billed_month is not None else 'pending', str(actual), billed_month, attempt_id))
                if actual > row['ceiling']:
                    db.execute('UPDATE provider_budget_opening SET stopped=1 WHERE scope=?', (scope,))
        except sqlite3.Error as exc:
            raise BudgetUnavailable('budget ledger failed') from exc
