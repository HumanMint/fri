"""Fri links a post it found by pointing at it: only a link it was shown goes out, never a made-up one."""

import asyncio
import datetime as dt
import json
from unittest.mock import AsyncMock, patch

import pytest

from compat_tests.mention_helpers import environment
from compat_tests.test_fri_times import delivered, model, saved_replies

FOUND = 'https://discord.com/channels/123/2/1300000000000000005'
MADE_UP = 'https://discord.com/channels/123/2/1300000000000000009'


def read(url=FOUND):
    return {'action_result': {'kind': 'history_search', 'messages': [
        {'id': url.rsplit('/', 1)[1], 'author': 'kev', 'text': '', 'attachments': ['video'], 'source': url}]}}


@pytest.mark.parametrize('reply, sent', [
    (f'this one: {FOUND}', f'this one: <{FOUND}>'),
    (f'this one: <{FOUND}>', f'this one: <{FOUND}>'),
    (f'[kev’s clip]({FOUND})', f'[kev’s clip](<{FOUND}>)'),
    (f'[kev’s clip](<{FOUND}>)', f'[kev’s clip](<{FOUND}>)'),
    (f'this one: {MADE_UP}', 'this one: '),
    (f'[kev’s clip]({MADE_UP})', 'kev’s clip'),
    (f'{FOUND.replace("discord.com", "ptb.discord.com")}', 'can’t link that one.'),
    (f'{FOUND}5', 'can’t link that one.'),
    (f'{FOUND}/', 'can’t link that one.'),
    (f'{FOUND}?ref=1', 'can’t link that one.'),
    ('kev posted it tuesday, no link needed', 'kev posted it tuesday, no link needed'),
    ('the docs: https://example.com/a', 'the docs: https://example.com/a'),
    (f'[{MADE_UP}]({FOUND}/)', 'can’t link that one.'),
    (f'[{MADE_UP}](<{FOUND}>)', f'<{FOUND}>'),
    (f'**{FOUND}**this is the clip', f'**<{FOUND}>**this is the clip'),
    (f'||{FOUND}||spoiler', f'||<{FOUND}>||spoiler'),
    (f'~~{FOUND}~~gone', f'~~<{FOUND}>~~gone'),
    (f'__{FOUND}__under', f'__<{FOUND}>__under'),
    (f'https://discord.com/channels/123<{MADE_UP}>/2/1300000000000000009', 'can’t link that one.'),
])
def test_a_reply_keeps_only_post_links_the_model_was_shown(reply, sent):
    from fri.fri_links import link_posts
    assert link_posts(reply, read()) == sent


@pytest.mark.parametrize('where', ['source', 'reply_target', 'invited_context', 'inspected_images', 'action_results'])
def test_shown_links_come_from_what_the_model_read(where):
    from fri.fri_links import link_posts, shown
    row = {'source': {'id': '1300000000000000005', 'url': FOUND}, 'text': f'see {MADE_UP}'}
    context = {'source': {'url': FOUND}} if where == 'source' else {
        'action_results': [{'messages': [{'source': FOUND}]}]} if where == 'action_results' else {where: [row]}
    assert shown(context) == {FOUND}
    assert link_posts(f'{FOUND} {MADE_UP}', context) == f'<{FOUND}> '
    assert shown({'recent': [row], 'turns': [{'reply': FOUND}], 'summary': FOUND}) == set()


def test_a_read_then_the_answer_links_the_post_it_found_and_drops_a_made_up_one(monkeypatch, tmp_path):
    async def scenario():
        fri, agent, _, _, channel, message, calls, _ = environment(monkeypatch, tmp_path, channel_id=1)
        clip = message('the clip from tuesday', user=30, age=15*60)
        clip.jump_url = f'https://discord.com/channels/123/1/{clip.id}'
        event = message('<@99> where was kev’s clip')
        event.jump_url = f'https://discord.com/channels/123/1/{event.id}'
        fake = f'https://discord.com/channels/123/1/{clip.id+1}'
        sent = model(fri, tmp_path, [{'action': {'kind': 'read_recent', 'channel_id': str(channel.id), 'window': 'recent'}},
                                     f'here: {clip.jump_url} (or {fake})'])
        texts = delivered(event)
        try:
            with patch('fri.fri_agent.asyncio.sleep', new=AsyncMock()):
                await agent.handle(event)
            output = next(item['output'] for item in sent[1]['input'] if item.get('type') == 'function_call_output')
            assert clip.jump_url in str(json.loads(output)['receipt'])
            assert texts == [f'here: <{clip.jump_url}> (or )']
            assert saved_replies(calls) == texts  # Its own channel's read: kept as delivered.
            assert 'link posts you found' in sent[0]['instructions']
        finally:
            await fri.close()
    asyncio.run(scenario())


def test_web_search_receipt_keeps_cited_post_links_and_truncates_cleanly(monkeypatch, tmp_path):
    async def scenario():
        fri, agent, _, _, _, message, _, _ = environment(monkeypatch, tmp_path, channel_id=1)
        question = 'what did the python discord say about the release, with sources'
        event = message('<@99> '+question)
        receipt = {'kind': 'web_search', 'query': question, 'answer': 'public evidence', 'sources': [FOUND],
                   'checked_at': dt.datetime.now(dt.timezone.utc).isoformat()}
        monkeypatch.setattr('fri.fri_actions.lookup', AsyncMock(return_value=(receipt, {}, 'completed')))
        model(fri, tmp_path, [{'action': {'kind': 'web_search', 'query': question}}, f'they posted it [here]({FOUND})'])
        texts = delivered(event)
        try:
            with patch('fri.fri_agent.asyncio.sleep', new=AsyncMock()):
                await agent.handle(event)
            assert texts == [f'they posted it [here](<{FOUND}>)']
        finally:
            await fri.close()
    asyncio.run(scenario())


def test_receipt_fallback_links_and_utf16_fit():
    from fri.fri_links import EMPTY
    from fri.fri_outcomes import fallback, receipt
    assert fallback([receipt('web_search', {'answer': f'it is {FOUND} or {MADE_UP}', 'sources': [FOUND]})]) == (
        f'it is <{FOUND}> or ')
    assert fallback([receipt('gene_command', {'output': f'queued {FOUND}', 'sources': [FOUND]})]) == (
        'gene returned:\nqueued ')
    sent = fallback([receipt('web_search', {'answer': '🙂'*880+' '+FOUND+' and more', 'sources': [FOUND]})])
    assert len(sent.encode('utf-16-le'))//2 <= 1800
    assert f'<{FOUND}>' in sent or 'discord' not in sent
    assert fallback([receipt('web_search', {'answer': '🙂'*885+FOUND, 'sources': [{'url': FOUND}]})]) == EMPTY
    assert fallback([receipt('web_search', {'answer': '🙂'*905+'https:', 'sources': []})]) == '🙂'*900
