"""Which provider answers a model call, and the one handover to the other when the first can't answer at all."""

from .private_files import private_json

# The plan's tiers on Claude; the effort name carries over unchanged.
TIERS = {'gpt-6.2-sol': 'claude-opus-5-5', 'gpt-6.1-sol': 'claude-opus-5-5',
         'gpt-6.1-terra': 'claude-sonnet-5-5', 'gpt-6-luna': 'claude-haiku-5-5'}
# Dollars per million tokens: input, output, cache read, cache write (5 minutes). Web search is $10 per 1,000.
PRICES = {'claude-opus-5-5': (4.0, 20.0, 0.20, 5.0), 'claude-sonnet-5-5': (2.0, 10.0, 0.10, 2.5),
          'claude-haiku-5-5': (0.10, 0.50, 0.01, 0.125)}
WEB_SEARCH_MICROS = 10_000
CAPABILITY = 'model-provider'  # The controller says which provider is primary (provider on /chat/context).
# Every failover a receipt may name, as the controller takes them; 'refusal' is recorded, never failed over.
REASONS = ('rate_limited', 'overloaded', 'billing', 'auth', 'connection', 'usage_limit', 'refusal')
MAX_COST_MICROS = 1_000_000_000  # The most one receipt may carry.
SPOOL = 'provider'  # usage/provider/: receipts with their provider, cost and failover (see save_receipt).


def save_receipt(usage, report, provider, cost_micros, failover=None):
    """Queue the base receipt and return the richest payload to post for this attempt."""
    name = report['attempt_id'] + '.json'
    payload = report
    if provider == 'claude' or failover:
        # The legacy Responses receipt schema uses the same tag for plan and keyed requests.
        receipt_provider = 'chatgpt' if provider == 'openai' else provider
        payload = {**report, 'provider': receipt_provider, 'cost_micros': cost_micros}
        if failover:
            payload['failover'] = failover
        # Write first so an interruption between the writes still leaves every field on disk.
        private_json(usage / SPOOL / name, payload)
    private_json(usage / name, report)
    return payload


def metadata_stored(response):
    """A legacy controller can accept a receipt while dropping its metadata."""
    return isinstance(response, dict) and response.get('metadata_stored') is True


class Failover(Exception):
    """Raised by a backend that produced no output: the other provider may be tried. `result` is the failed attempt to
    record, or None when nothing was sent (no key, the latch, no SDK)."""

    def __init__(self, reason, result=None):
        super().__init__(reason)
        self.reason, self.result = reason, result


def route(config, plan_model, effort, *, metered=False):
    """[(provider, model, effort), ...]: the primary, then the fallback. `config` is what the controller returned
    (/chat/context): its `provider` and `claude_chat_model` ('' = the tier map); an older controller sends neither, so
    the plan stays primary. Plan model ids only: the controller never stores a Claude id in them."""
    plan = ('openai' if metered else 'chatgpt', plan_model, effort)
    if config.get('claude_spend_guard') is True:
        return [plan]
    claude = ('claude', config.get('claude_chat_model') or TIERS.get(plan_model, 'claude-opus-5-5'), effort)
    return [claude, plan] if metered or config.get('provider') == 'claude' else [plan, claude]


def cost_micros(model, fresh, output, read=0, written=0, searches=0):
    """Integer micro-dollars from a Claude response's usage: uncached input, output (thinking included), cache reads
    and cache writes, each at its own price, capped at what a receipt may carry. None for a model without a price."""
    if model not in PRICES:
        return None
    price_in, price_out, price_read, price_write = PRICES[model]
    return min(round(fresh*price_in + output*price_out + read*price_read + written*price_write)
               + searches*WEB_SEARCH_MICROS, MAX_COST_MICROS)


async def call(order, attempt, record=None):
    """attempt(provider, model, effort) -> result. Tries order[0]; on Failover, tries order[1] once. Each backend runs
    the turn's full checks after its own sign-in, right before its request (see Chat.respond). record(provider, model,
    effort, result, failover) is called for each attempt that sent something, as it ends, so a stop before the next one
    still keeps the first one's usage.

    Returns (result, attempts). The result is the answering attempt's, or the last failed one's."""
    attempts, last = [], None
    for provider, model, effort in order[:2]:
        try:
            result, failover = await attempt(provider, model, effort), None
        except Failover as exc:
            result, failover = exc.result, exc.reason
        if result is not None:
            attempts.append((provider, model, effort, result, failover))
            if record:
                record(provider, model, effort, result, failover)
            last = result
        if failover is None:
            return result, attempts
    return last, attempts

# Normalized, explicit terms: callers must prove the request matches these before pricing it.
CLAUDE_WEB = {
    'initial': (3, 2), 'refine': (2, 1),
}
OPENAI_PRICES = {
    'gpt-6.2-sol': (2, 10, .1, 2.5), 'gpt-6.1-sol': (2, 10, .1, 2.5),
    'gpt-6.1-terra': (1, 5, .05, 1.25), 'gpt-6-luna': (.1, .5, .01, .125),
}

def _exact(value, expected):
    return type(value) is type(expected) and (
        all(k in value and _exact(value[k], v) for k, v in expected.items()) and len(value) == len(expected)
        if isinstance(expected, dict) else all(_exact(a, b) for a, b in zip(value, expected, strict=True))
        if isinstance(expected, list) and len(value) == len(expected) else value == expected)

def request_ceiling(terms, *, build=False):
    """Price only an explicitly normalized, supported physical request; None means inapplicable."""
    from fractions import Fraction
    from math import ceil
    if not isinstance(terms, dict) or any(type(terms.get(k)) is not str for k in ('provider', 'model', 'role')):
        return None
    provider, model, role = terms['provider'], terms['model'], terms['role']
    common = {'provider': provider, 'model': model, 'role': role, 'region': 'global'}
    if provider == 'claude' and model in PRICES:
        web = role in CLAUDE_WEB
        if role not in ('reply', 'flat_retry', 'analysis', *CLAUDE_WEB):
            return None
        tools = []
        if web:
            searches, fetches = CLAUDE_WEB[role]
            tools = [dict(type='web_search_20260209', allowed_callers=['direct'], max_uses=searches),
                     dict(type='web_fetch_20260209', allowed_callers=['direct'], max_uses=fetches,
                          max_content_tokens=8000)]
        output = 5000 if web else 6000 if role == 'analysis' else 16000
        expected = {**common, 'speed': 'standard', 'cache_ttl': '5m', 'managed_fallback': False,
                    'tools': tools, 'sampling_iterations': 10 if web else 1, 'max_output_tokens': output,
                    'unpriced_fees': False}
        if build:
            return expected
        if not _exact(terms, expected):
            return None
        rates = PRICES[model]
        multiplier = 5 if model == 'claude-haiku-5-5' else 1
        cost = (10 if web else 1) * 1_000_000 * Fraction(str(rates[3])) * multiplier
        cost += output * Fraction(str(rates[1])) * multiplier
        return ceil(cost + (searches * WEB_SEARCH_MICROS if web else 0))
    if provider == 'openai' and model in OPENAI_PRICES and role in ('reply', 'analysis'):
        expected = {**common, 'service_tier': 'default', 'cache_ttl': '30m', 'stateless': True,
                    'truncation': 'disabled', 'tools': [], 'max_output_tokens': 128000, 'unpriced_fees': False}
        if build:
            return expected
        if not _exact(terms, expected):
            return None
        rates = OPENAI_PRICES[model]
        inputs = 922000 if model == 'gpt-6.2-sol' else 1050000
        return ceil(inputs * Fraction(str(rates[3])) * 2 + 128000 * Fraction(str(rates[1])) * Fraction(3, 2))
    return None
def settlement_micros(terms, usage):
    """Price verified final usage, including overages. Return None for incomplete or inconsistent evidence."""
    from fractions import Fraction
    from math import ceil
    if request_ceiling(terms) is None or not isinstance(usage, dict):
        return None
    provider, model, role = terms['provider'], terms['model'], terms['role']
    keys = {'effective_model', 'effective_tier', 'final', 'input', 'output', 'read', 'written', 'write_5m',
            'write_1h', 'searches'} if provider == 'claude' else {
                'effective_model', 'effective_tier', 'final', 'input', 'output', 'read', 'written',
                'write_30m', 'write_12h', 'reasoning', 'total'}
    if set(usage) != keys or usage['effective_model'] != model or usage['effective_tier'] != (
            'standard' if provider == 'claude' else 'default') or usage['final'] is not True:
        return None
    if any(type(usage[k]) is not int or usage[k] < 0 for k in keys - {'effective_model', 'effective_tier', 'final'}):
        return None
    i, o, read, written = (usage[k] for k in ('input', 'output', 'read', 'written'))
    if provider == 'claude':
        if (usage['write_5m'] != written or usage['write_1h'] != 0
                or (role not in CLAUDE_WEB and usage['searches'] != 0)):
            return None
        fresh, rates = i, PRICES[model]
        factor = 5 if model == 'claude-haiku-5-5' and i + read + written > 100000 else 1
    else:
        if (usage['write_30m'] != written or usage['write_12h'] != 0 or read + written > i
                or usage['total'] != i + o or usage['reasoning'] > o):
            return None
        fresh, rates = i - read - written, OPENAI_PRICES[model]
        factor = 2 if i > 272000 else 1
    rate = [Fraction(str(x)) for x in rates]
    output_factor = Fraction(3, 2) if provider == 'openai' and factor == 2 else factor
    cost = factor * (fresh * rate[0] + read * rate[2] + written * rate[3]) + o * rate[1] * output_factor
    return ceil(cost + (usage['searches'] * WEB_SEARCH_MICROS if provider == 'claude' else 0))


def web_blocks_ok(blocks):
    if not isinstance(blocks, list):
        return False
    for block in blocks:
        if not isinstance(block, dict) or block.get('type') not in (
                'text', 'thinking', 'redacted_thinking', 'server_tool_use',
                'web_search_tool_result', 'web_fetch_tool_result'):
            return False
        if block['type'] in ('server_tool_use', 'web_search_tool_result', 'web_fetch_tool_result'):
            if block.get('caller') not in (None, {'type': 'direct'}):
                return False
            if block['type'] == 'server_tool_use' and block.get('name') not in ('web_search', 'web_fetch'):
                return False
            if block['type'] == 'web_search_tool_result':
                content = block.get('content')
                if not (isinstance(content, list) and all(isinstance(item, dict) and item.get('type') == 'web_search_result'
                                                          for item in content) or
                        isinstance(content, dict) and content.get('type') == 'web_search_tool_result_error'):
                    return False
            if block['type'] == 'web_fetch_tool_result':
                content = block.get('content')
                if not isinstance(content, dict) or content.get('type') not in ('web_fetch_result', 'web_fetch_tool_result_error'):
                    return False
    return True


def terminal_cost(terms, final, *, complete):
    """Price a supported native terminal receipt, or retain the hold when evidence is missing."""
    if (request_ceiling(terms) is None or terms['role'] not in ('reply', 'flat_retry', 'analysis', *CLAUDE_WEB)
            or complete is not True or not isinstance(final, dict)):
        return None
    try:
        provider, data = terms['provider'], final['usage']
        def blocks_ok(blocks, kinds):
            return isinstance(blocks, list) and all(isinstance(block, dict) and block.get('type') in kinds
                                                    for block in blocks)

        if provider == 'claude':
            if not isinstance(data, dict):
                return None
            web = terms['role'] in CLAUDE_WEB
            tools = data.get('server_tool_use')
            # These validated non-web terms describe a direct request with no tools or fallback.
            inferred = not web and tools is None
            if inferred:
                fields = {'id', 'type', 'role', 'model', 'content', 'usage', 'stop_reason', 'stop_sequence',
                          'stop_details', 'container', 'context_management', 'input_transformations', 'diagnostics'}
                block_fields = {'text': {'type', 'text', 'citations'}, 'thinking': {'type', 'thinking', 'signature'},
                                'redacted_thinking': {'type', 'data'}}
                if (set(final) - fields or final.get('stop_reason') not in ('end_turn', 'refusal') or
                        final.get('type', 'message') != 'message' or final.get('role', 'assistant') != 'assistant' or
                        any(final.get(k) is not None for k in ('stop_sequence', 'stop_details', 'diagnostics')) or
                        not blocks_ok(final.get('content'), block_fields) or
                        any(set(block) - block_fields[block['type']] or block.get('citations') is not None
                            for block in final['content'])):
                    return None
                tools = {}
            if (data['speed'] != 'standard' or data['inference_geo'] != 'global' or not isinstance(tools, dict)
                    or not (web_blocks_ok(final.get('content')) if web else
                            blocks_ok(final.get('content', []), ('text', 'thinking', 'redacted_thinking')))
                    or set(tools) - {'web_search_requests', 'web_fetch_requests'}
                    or any(type(v) is not int or v < 0 or (not web and v != 0) for v in tools.values())
                    or (web and 'web_search_requests' not in tools)):
                return None
            if web or inferred:
                allowed = {'input_tokens', 'output_tokens', 'cache_creation_input_tokens', 'cache_read_input_tokens',
                           'cache_creation', 'inference_geo', 'iterations', 'output_tokens_details', 'server_tool_use',
                           'service_tier', 'speed', 'fallback_credit'}
                if (set(data) - allowed or data.get('fallback_credit') is not None or
                        any(final.get(k) is not None for k in ('container', 'context_management', 'input_transformations'))):
                    return None
                details = data.get('output_tokens_details')
                if details is not None and (not isinstance(details, dict) or set(details) != {'thinking_tokens'} or
                        type(details['thinking_tokens']) is not int or not 0 <= details['thinking_tokens'] <= data['output_tokens']):
                    return None
                iterations = data.get('iterations')
                if inferred and iterations is not None:
                    return None
                if iterations is not None:
                    if not isinstance(iterations, list) or not iterations or len(iterations) > 10:
                        return None
                    fields = ('input_tokens', 'output_tokens', 'cache_read_input_tokens', 'cache_creation_input_tokens')
                    for item in iterations:
                        if (not isinstance(item, dict) or set(item) - {*fields, 'type', 'model', 'cache_creation'} or
                                item.get('type') != 'message' or item.get('model') not in (None, final['model']) or
                                any(type(item.get(k)) is not int or item[k] < 0 for k in fields)):
                            return None
                        bucket = item.get('cache_creation')
                        if bucket is not None and not _exact(bucket, {
                                'ephemeral_5m_input_tokens': item['cache_creation_input_tokens'],
                                'ephemeral_1h_input_tokens': 0}):
                            return None
                    if any(sum(item[k] for item in iterations) != data[k] for k in fields):
                        return None
                if (final['model'] == 'claude-haiku-5-5' and (iterations is None or len(iterations) != 1) and
                        sum(data[k] for k in ('input_tokens', 'cache_read_input_tokens', 'cache_creation_input_tokens')) > 100000):
                    return None
            cache = data.get('cache_creation')
            if web and cache is None and _exact(data.get('cache_creation_input_tokens'), 0):
                cache = {'ephemeral_5m_input_tokens': 0, 'ephemeral_1h_input_tokens': 0}
            if not isinstance(cache, dict) or set(cache) != {'ephemeral_5m_input_tokens', 'ephemeral_1h_input_tokens'}:
                return None
            usage = dict(effective_model=final['model'], effective_tier=data['service_tier'], final=True,
                         input=data['input_tokens'], output=data['output_tokens'], read=data['cache_read_input_tokens'],
                         written=data['cache_creation_input_tokens'], write_5m=cache['ephemeral_5m_input_tokens'],
                         write_1h=cache['ephemeral_1h_input_tokens'], searches=tools['web_search_requests'] if web else 0)
        else:
            tools = final['tool_usage']
            output = final.get('output', [])
            if (not isinstance(tools, dict) or set(tools) - {'web_search', 'image_gen'} or
                    not blocks_ok(output, ('message', 'reasoning')) or
                    any(not blocks_ok(item.get('content'), ('output_text', 'refusal'))
                        for item in output if item['type'] == 'message') or
                    ('web_search' in tools and not _exact(tools['web_search'], {'num_requests': 0}))):
                return None
            if 'image_gen' in tools:
                image = tools['image_gen']
                if not isinstance(image, dict):
                    return None
                expected = {'input_tokens': 0, 'input_tokens_details': {'image_tokens': 0, 'text_tokens': 0},
                            'output_tokens': 0, 'total_tokens': 0}
                optional = {'cached_tokens': 0, 'cached_tokens_details': {'cached_image_tokens': 0, 'cached_text_tokens': 0},
                            'output_tokens_details': {'image_tokens': 0, 'text_tokens': 0}}
                if not _exact(image, {**expected, **{k: v for k, v in optional.items() if k in image}}):
                    return None
            inp, out = data['input_tokens_details'], data['output_tokens_details']
            cache = (inp['cache_write_tokens_details'] if 'cache_write_tokens_details' in inp else
                     {'ttl_30m_tokens': 0, 'ttl_12h_tokens': 0} if _exact(inp['cache_write_tokens'], 0) else None)
            if not isinstance(cache, dict) or set(cache) != {'ttl_30m_tokens', 'ttl_12h_tokens'}:
                return None
            usage = dict(effective_model=final['model'], effective_tier=final['service_tier'], final=True,
                         input=data['input_tokens'], output=data['output_tokens'], read=inp['cached_tokens'],
                         written=inp['cache_write_tokens'], write_30m=cache['ttl_30m_tokens'],
                         write_12h=cache['ttl_12h_tokens'], reasoning=out['reasoning_tokens'], total=data['total_tokens'])
        return settlement_micros(terms, usage)
    except (KeyError, TypeError):
        return None
