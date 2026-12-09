"""The ordinary release evaluator propagates interrupted Claude grader streams."""

import json

import anthropic
import httpx2
import pytest
from test_dev_eval import release_run

from fri import fri_eval


def test_the_release_path_still_raises_on_an_interrupted_claude_grader(tmp_path, monkeypatch, capsys):
    key = tmp_path / 'fake-key'
    key.write_text('fixture-only-claude-key')
    monkeypatch.setenv('FRI_ANTHROPIC_KEY_FILE', str(key))

    class Cut(httpx2.AsyncByteStream):
        async def __aiter__(self):
            start = {'type': 'message_start', 'message': {
                'id': 'msg_1', 'type': 'message', 'role': 'assistant', 'model': 'claude-opus-5-5',
                'content': [], 'stop_reason': None, 'stop_sequence': None,
                'usage': {'input_tokens': 60, 'output_tokens': 1}}}
            yield ('event: message_start\ndata: ' + json.dumps(start) + '\n\n').encode()
            raise httpx2.ReadError('fixture interrupted')

    hits = []

    def provider(request):
        hits.append(request)
        return httpx2.Response(200, stream=Cut(), headers={'content-type': 'text/event-stream'})

    monkeypatch.setattr(anthropic, 'DefaultAsyncHttpxClient', lambda **kwargs: httpx2.AsyncClient(
        transport=httpx2.MockTransport(provider), **kwargs))
    main = fri_eval.main

    async def with_claude_grader(*args, **kwargs):
        return await main(*args, **kwargs, grader={'provider': 'claude'})

    monkeypatch.setattr(fri_eval, 'main', with_claude_grader)
    with pytest.raises(httpx2.ReadError, match='fixture interrupted'):
        release_run(tmp_path, monkeypatch, capsys, 'sass')
    assert len(hits) == 1
