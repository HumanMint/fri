"""A scripted stand-in for the `anthropic` SDK, installed for scripted runs only.

Fri imports the SDK lazily (`sys.modules.get('anthropic')`), so a scripted run puts this module there: every Claude
request Fri builds goes through the replay's ModelTransport (checkpoint, provider sink, script, budget) and no real
client exists. The integration venv has no `anthropic` package, which is why this is a module and not a patched
http client. It covers what Fri reads: `AsyncAnthropic(...).beta.messages.stream(**request)`, the final message and
the error classes Fri's failover maps.
"""

import json
from types import SimpleNamespace

import httpx

URL = 'https://api.anthropic.com/v1/messages'


class APIError(Exception):
    pass


class APIStatusError(APIError):
    status_code = 500


class BadRequestError(APIStatusError):
    status_code = 400


class AuthenticationError(APIStatusError):
    status_code = 401


class PermissionDeniedError(APIStatusError):
    status_code = 403


class RateLimitError(APIStatusError):
    status_code = 429


class APIConnectionError(APIError):
    pass


transport = None  # Set by Replay for the run.


def DefaultAsyncHttpxClient(**kwargs):  # noqa: N802 (the SDK's name)
    return None  # Never used: requests go to the replay's transport.


class _Stream:
    def __init__(self, request):
        self.request, self.message = request, None

    async def __aenter__(self):
        body = json.dumps(self.request, sort_keys=True).encode()
        response = await transport.handle_async_request(httpx.Request('POST', URL, content=body))
        data = json.loads(response.content)
        self.message = SimpleNamespace(
            model=data['model'], stop_reason=data['stop_reason'],
            content=[SimpleNamespace(**block) for block in data['content']],
            usage=SimpleNamespace(cache_read_input_tokens=0, cache_creation_input_tokens=0, **data['usage']))
        return self

    async def __aexit__(self, *exc):
        return False

    async def __aiter__(self):
        yield SimpleNamespace(type='message_stop')

    async def get_final_message(self):
        return self.message


class AsyncAnthropic:
    def __init__(self, **kwargs):
        self.beta = SimpleNamespace(messages=SimpleNamespace(stream=lambda **request: _Stream(request)))

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


def is_claude(request):
    return request.url.host == 'api.anthropic.com'


def classify(payload):
    if any(str(tool.get('type', '')).startswith('web_search') for tool in payload.get('tools', [])):
        return 'web'
    schema = ((payload.get('output_config') or {}).get('format') or {}).get('schema') or {}
    return 'conversation' if 'response_kind' in (schema.get('properties') or {}) else 'internal'


def as_plan(payload):
    """A Claude request in the plan request's shape, so the harness's manifest reads both the same way."""
    def part(block):
        kind = {'text': 'input_text', 'image': 'input_image'}.get(block.get('type'), block.get('type'))
        return {**block, 'type': kind}

    return {'model': payload.get('model'),
            'instructions': system if isinstance(system := payload.get('system') or '', str)  # str for background roles
                            else ''.join(block.get('text', '') for block in system),
            'reasoning': {'effort': (payload.get('output_config') or {}).get('effort')},
            'input': [{**m, 'content': [part(b) for b in m['content']] if isinstance(m['content'], list)
                       else m['content']} for m in payload.get('messages', [])],
            'text': {'format': (payload.get('output_config') or {}).get('format') or {}}}


def response(row, payload):
    return httpx.Response(200, json={'model': payload['model'], 'stop_reason': 'end_turn',
                                     'content': [{'type': 'text', 'text': json.dumps(row)}],
                                     'usage': {'input_tokens': len(json.dumps(payload))//4, 'output_tokens': 40}})
