"""A reply whose shortcut flag contradicts the rest of it: the flag is void and the reply stands, never "garbled"."""

import asyncio
import json
from types import SimpleNamespace

import httpx
import pytest

from fri.fri_chat import UNREADABLE, Chat, ChatResult, parse_reply
from fri.fri_times import ASK

DRAFT = 'Send the bot error messages to the mod log channel instead of general'
CHAT = {'source': {'kind': 'discord_message', 'channel_id': '1'}, 'acknowledgments_enabled': True}
FIELDS = ('reply', 'draft', 'notes', 'response_kind', 'reaction', 'action', 'status', 'allow_closing', 'error')


def output(**fields):
    body = {'response_kind': 'reply', 'reaction': None, 'reply': 'drafted it, hit review when ready',
            'request_draft': None, 'notes': [], **fields}
    return json.dumps({key: value for key, value in body.items() if value is not ...})


def parsed(text, context=CHAT):
    result = parse_reply(ChatResult(status='completed'), text, dict(context))  # As the provider call leaves it.
    return {key: getattr(result, key) for key in FIELDS}


def test_a_flag_on_a_reply_with_a_draft_is_void_and_the_reply_stands():
    flagged = parsed(output(request_draft=DRAFT, allow_closing=True))
    assert flagged == parsed(output(request_draft=DRAFT, allow_closing=...))
    assert flagged['status'] == 'completed' and flagged['draft'] == DRAFT and flagged['allow_closing'] is False


@pytest.mark.parametrize('kind, reaction', [('react', '👍'), ('quiet', None)])
def test_a_flag_on_an_acknowledgment_is_void_and_the_acknowledgment_stands(kind, reaction):
    flagged = parsed(output(response_kind=kind, reaction=reaction, reply='', allow_closing=True))
    assert flagged == parsed(output(response_kind=kind, reaction=reaction, reply='', allow_closing=...))
    assert flagged['status'] == 'completed' and flagged['response_kind'] == kind
    assert flagged['reaction'] == reaction and flagged['allow_closing'] is False


def test_a_draft_whose_time_cannot_render_asks_for_the_time_with_the_flag_void():
    draft = 'Post the event reminder at [[time tomorrow 8pm EST]] in announcements'
    flagged = parsed(output(request_draft=draft, allow_closing=True))
    assert flagged == parsed(output(request_draft=draft, allow_closing=...))
    assert flagged['status'] == 'completed' and flagged['response_kind'] == 'reply'
    assert flagged['reply'] == ASK and flagged['draft'] is None and flagged['allow_closing'] is False


@pytest.mark.parametrize('flag', ['true', 1, None])
def test_a_flag_that_is_not_a_boolean_is_still_refused(flag):
    refused = parsed(output(allow_closing=flag))
    assert refused['status'] == 'invalid_output' and refused['error'] == UNREADABLE
    result = parse_reply(ChatResult(status='completed'), output(allow_closing=flag), dict(CHAT))
    assert result.detail == 'Only a completed text exchange can allow a shortcut'


def test_a_flag_on_a_plain_text_reply_still_allows_the_shortcut():
    flagged = parsed(output(allow_closing=True))
    assert flagged['status'] == 'completed' and flagged['draft'] is None and flagged['allow_closing'] is True


def test_a_reply_without_the_flag_is_unchanged():
    assert parsed(output(allow_closing=...)) == {
        'reply': 'drafted it, hit review when ready', 'draft': None, 'notes': [], 'response_kind': 'reply',
        'reaction': None, 'action': None, 'status': 'completed', 'allow_closing': False, 'error': ''}


def test_the_reply_model_drafting_a_change_with_the_flag_set_is_delivered_with_its_draft():
    body = output(reply='drafted the change, check it over', request_draft=DRAFT, allow_closing=True)
    event = {'type': 'response.completed', 'response': {'status': 'completed', 'usage': {'input_tokens': 3}, 'output': [
        {'type': 'message', 'content': [{'type': 'output_text', 'text': body}]}]}}

    def model_reply(request):
        return httpx.Response(200, text=f'data: {json.dumps(event)}\n\n')

    async def scenario():
        chat = Chat(SimpleNamespace(access_token=lambda: 'fictional'), httpx.MockTransport(model_reply))
        context = {'turns': [], 'facts': [], 'model': 'gpt-6.1-sol', 'effort': 'high', **CHAT}
        return await chat.respond('can you make the bot send its error messages to the mod log instead', context)
    result = asyncio.run(scenario())
    assert result.status == 'completed' and result.error == ''
    assert result.reply == 'drafted the change, check it over' and result.draft == DRAFT
    assert result.allow_closing is False
