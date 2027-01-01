"""Which provider answers a model call, and the one handover to the other when the first can't answer at all."""

import os

from .private_files import private_json

# The plan's tiers on Claude; the effort name carries over unchanged.
TIERS = {'gpt-6.2-sol': 'claude-opus-5-6', 'gpt-6.1-sol': 'claude-opus-5-6',
         'gpt-6.1-terra': 'claude-sonnet-5-6', 'gpt-6-luna': 'claude-haiku-5-5'}
# With an OpenAI API key, the backup for each Claude family and the effort it runs at, unless the call keeps its own.
BACKUPS = {'opus': ('gpt-6.3-astra', 'low'), 'sonnet': ('gpt-6.2-sol', 'medium'), 'haiku': ('gpt-6.1-terra', 'medium')}
# Dollars per million tokens: input, output, cache read, cache write (5 minutes). Web search is $10 per 1,000.
# OpenAI's are for up to 272K input tokens; Fri never sends more.
PRICES = {'claude-opus-5-6': (4.0, 20.0, 0.20, 5.0), 'claude-sonnet-5-6': (2.0, 10.0, 0.10, 2.5),
          'claude-opus-5-5': (4.0, 20.0, 0.20, 5.0), 'claude-sonnet-5-5': (2.0, 10.0, 0.10, 2.5),
          'claude-haiku-5-5': (0.10, 0.50, 0.01, 0.125),
          'gpt-6.3-astra': (8.0, 40.0, 0.40, 10.0), 'gpt-6.2-sol': (2.0, 10.0, 0.10, 2.5),
          'gpt-6.1-sol': (2.0, 10.0, 0.10, 2.5), 'gpt-6.1-terra': (1.0, 5.0, 0.05, 1.25),
          'gpt-6-luna': (0.10, 0.50, 0.01, 0.125)}
WEB_SEARCH_MICROS = 10_000
MAX_COST_MICROS = 1_000_000_000  # The most one receipt may carry.


def keyed():
    """Whether OpenAI calls use an API key instead of the ChatGPT plan's sign-in."""
    return bool(os.environ.get('FRI_OPENAI_KEY_FILE'))


def save_receipt(usage, report, provider, cost_micros, failover=None):
    """Queue one attempt's receipt and return it, with its provider, cost and failover when there is a cost to tell."""
    if provider == 'claude' or failover or cost_micros is not None:
        # The receipt schema uses the same tag, 'chatgpt', for plan and keyed requests.
        report = {**report, 'provider': provider, 'cost_micros': cost_micros}
        if failover:
            report['failover'] = failover
    private_json(usage / (report['attempt_id'] + '.json'), report)
    return report


class Failover(Exception):
    """Raised by a backend that produced no output: the other provider may be tried. `result` is the failed attempt to
    record, or None when nothing was sent (no key, the latch, no SDK)."""

    def __init__(self, reason, result=None):
        super().__init__(reason)
        self.reason, self.result = reason, result


def route(config, plan_model, effort):
    """[(provider, model, effort), ...]: the primary, then the fallback. `config` is what the controller returned
    (/chat/context): its `provider` and `claude_chat_model` ('' = the tier map); an older controller sends neither, so
    the plan stays primary. Plan model ids only: the controller never stores a Claude id in them. With an API key and
    Claude the owner's choice (the spend guard reports 'chatgpt' meanwhile), OpenAI's entry is that Claude's backup,
    at the call's own effort with `keep_effort`."""
    plan, guarded = ('chatgpt', plan_model, effort), config.get('claude_spend_guard') is True
    claude = ('claude', config.get('claude_chat_model') or TIERS.get(plan_model, 'claude-opus-5-6'), effort)
    if keyed() and (config.get('provider') == 'claude' or guarded and config.get('model_provider') != 'chatgpt'):
        model, usual = next((BACKUPS[family] for family in BACKUPS if family in claude[1]), BACKUPS['opus'])
        plan = ('chatgpt', model, effort if config.get('keep_effort') else usual)
    if guarded:
        return [plan]
    return [claude, plan] if config.get('provider') == 'claude' else [plan, claude]


def cost_micros(model, fresh, output, read=0, written=0):
    """Integer micro-dollars from a response's usage: uncached input, output (thinking included), cache reads
    and cache writes, each at its own price, capped at what a receipt may carry. None for a model without a price."""
    if model not in PRICES:
        return None
    price_in, price_out, price_read, price_write = PRICES[model]
    return min(round(fresh*price_in + output*price_out + read*price_read + written*price_write), MAX_COST_MICROS)


async def call(order, attempt, record=None):
    """attempt(provider, model, effort) -> result. Tries order[0]; on Failover, tries order[1] once. Each backend runs
    the turn's full checks after its own sign-in, right before its request (see Chat.respond). record(provider, model,
    effort, result, failover) is called for each attempt that sent something, as it ends, so a stop before the next one
    still keeps the first one's usage.

    Returns the answering attempt's result, or the last failed one's."""
    last = None
    for provider, model, effort in order[:2]:
        try:
            result, failover = await attempt(provider, model, effort), None
        except Failover as exc:
            result, failover = exc.result, exc.reason
        if result is not None:
            if record:
                record(provider, model, effort, result, failover)
            last = result
        if failover is None:
            return result
    return last
