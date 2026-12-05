"""Synthetic ordinary model request bytes captured on main 3d32067, before runtime edits.

Re-pinned for the owner-approved VOICE follow-up sentence: each body is the earlier pinned body plus that sentence.
"""
import asyncio
import datetime as dt
import hashlib
import json
from types import SimpleNamespace

import httpx
import pytest

from compat_tests.test_fri_chat import CONTEXT, response_event
from compat_tests.test_fri_history_search import setup
from fri import fri_social
from fri.fri_chat import Chat
from fri.fri_conversation import evidence

# SHA-256 of the complete HTTP request body, not a projection of selected fields.
MAIN_PAYLOADS = {
    'True:fri hi there': '6040dab53cd656bd4623b69d21d27058f72024df051d235baccf31a84cebff86',
    'True:fri how are you?': '6a8649ab720bbda480c813b035a6f2c0a7ec9cd3058b0bac99c6e2534b5df69e',
    'False:fri hi there': 'bb72d795e883fa8fb70449ee0bd8bea772be04d18e0933aed3cc3da4500f4418',
    'False:fri find me a good laptop': '69de17b9f1e743302ea30be0044a2dbbf2e8b6e20763a8777f7e33cb99bb8557',
}


async def payload(monkeypatch, tmp_path, public, text):
    class Clock(dt.datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(2026, 11, 10, 12, tzinfo=dt.timezone.utc)

    monkeypatch.setattr(fri_social, 'dt', SimpleNamespace(datetime=Clock, timezone=dt.timezone))
    fri, agent, actions, _, _, _ = setup(monkeypatch, tmp_path, public=public, text=text)
    captured = []

    async def transport(request):
        captured.append(request.content)
        return httpx.Response(200, text='data: '+json.dumps(response_event())+'\n\n')

    chat = Chat(SimpleNamespace(access_token=lambda: 'fictional'), httpx.MockTransport(transport))
    try:
        context = {**CONTEXT, **await evidence(agent, actions.event, []),
                   'actions': await actions.available()}
        assert not context['reply_target'] and 'history_search' not in context['actions']
        await chat.respond(text, context)
        return captured[0]
    finally:
        await fri.close()


@pytest.mark.parametrize('public,text', [(True, 'fri hi there'), (True, 'fri how are you?'),
                                         (False, 'fri hi there'), (False, 'fri find me a good laptop')])
def test_ordinary_model_payload_bytes_match_main(monkeypatch, tmp_path, public, text):
    digest = hashlib.sha256(asyncio.run(payload(monkeypatch, tmp_path, public, text))).hexdigest()
    assert digest == MAIN_PAYLOADS[f'{public}:{text}']
