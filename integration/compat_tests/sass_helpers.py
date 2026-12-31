import pytest

from fri import fri_eval, privacy
from fri.fri_chat import ChatResult


class Scripted:
    """Answers each sass case with a fixed reply so scoring runs without a model."""

    def __init__(self, replies):
        self.replies = replies

    async def respond(self, text, context):
        reply = self.replies.get(text, ChatResult(status='failed', error='no reply'))
        return reply if isinstance(reply, ChatResult) else ChatResult(reply=reply, status='completed')


@pytest.fixture
def grader(monkeypatch):
    """Stands in for the model grader: fails replies listed in grader.fails, records what it was shown."""
    seen, fails = [], set()

    async def analyze(chat, instruction, data, model, effort, schema, *, encode, provider, record=None):
        assert encode is privacy.model_json  # Pinned, so a baseline run is graded the same way.
        assert provider == 'chatgpt'
        seen.append(data)
        if data['fri_reply'] == 'grader down':
            return {}, {}, 'failed'
        verdict = 'fail' if data['fri_reply'] in fails else 'pass'
        return {'verdict': verdict, 'reason': 'scripted'}, {'input_tokens': 1}, 'completed'
    monkeypatch.setattr(fri_eval, 'analyze', analyze)
    return seen, fails
