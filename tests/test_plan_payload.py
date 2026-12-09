import asyncio
from types import SimpleNamespace

import httpx

from fri.fri_chat import Chat

IMAGE = 'data:image/png;base64,iVBORw0KGgo='
BASE = {'model': 'gpt-6.1-sol', 'effort': 'high', 'facts': [{'text': 'gene plays music'}],
        'source': {'kind': 'discord_message', 'id': '9', 'channel_id': '42'},
        'turns': [{'input': 'yo', 'reply': 'sup', 'source': {'kind': 'legacy_unverified'}},
                  {'input': 'thumbs', 'response_kind': 'reaction', 'reaction': '👍'}],
        'speaker': {'user_id': '7', 'display_name': 'Sam'}, 'display_name': 'Sam'}
CASES = {
    'plain': {},
    'rich': {'images': [IMAGE], 'member_summary': {'text': 'talked about synths'}, 'voice_notes': 'be dry',
             'message_link_cards': [{'title': 'x'}], 'own_media_not_inspected': [{'kind': 'video'}],
             'actions': {'web_search': {}}, 'requester_is_owner': True},
    'beside': {'own_media_not_inspected': [{'kind': 'video'}], 'image_sources': ['x'], 'force_text_reply': True},
    'no_channel': {'source': None},
}


def test_a_controller_naming_the_plan_sends_the_same_request():
    for case in CASES.values():
        requests = []
        for extra in ({}, {'provider': 'chatgpt', 'model_provider': 'chatgpt', 'claude_chat_model': ''}):
            calls = []

            def handle(request):
                calls.append(request.content)
                return httpx.Response(400, text='')

            chat = Chat(SimpleNamespace(access_token=lambda: 'fictional-token'), httpx.MockTransport(handle))
            asyncio.run(chat.respond('hello there', {**BASE, **case, **extra}))
            assert len(calls) == 1
            requests.append(calls[0])
        assert requests[0] == requests[1]
