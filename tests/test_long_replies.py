"""A finished reply over Discord's room is shortened at a sensible place, never refused as "garbled" (it was until 2026-12-31)."""

import asyncio
import json
import logging
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from fri.fri_chat import ChatResult, parse_reply
from fri.fri_image_share import send_reply
from fri.fri_memory import units
from fri.fri_outcomes import LIMIT, shorten
from fri.fri_web import cite_reply

POST = 'https://discord.com/channels/1/2/3'
CHAT = {'source': {'kind': 'discord_message', 'channel_id': '1', 'at': '2026-12-31T12:00:00+00:00'}}
FILL = ' '.join(['word']*340)+'.'  # 1,700 characters, one sentence.


def parsed(reply, context=CHAT, **fields):
    body = {'response_kind': 'reply', 'reaction': None, 'reply': reply, 'request_draft': None, 'notes': [], **fields}
    return parse_reply(ChatResult(status='completed'), json.dumps(body), dict(context))


def said(reply, context=CHAT):
    result = parsed(reply, context)
    assert result.status == 'completed' and not result.error and 0 < units(result.reply) <= LIMIT
    return result.reply


STEPS = [
    ('Down payment', 'you put in part of the price yourself, often 5 to 20 percent. on a $300,000 place that is up to $60,000.'),
    ('The loan', 'the bank lends you the rest and holds the home as security. stop paying and it can sell it.'),
    ('Interest', 'the yearly price of borrowing. a fixed rate stays put, a variable one moves with the market.'),
    ('Term', 'how long you take to pay it back, usually 25 or 30 years. longer means smaller payments but more interest.'),
    ('Monthly payment', 'the same sum each month. early on most of it is interest, near the end most of it pays off the loan.'),
    ('Escrow', 'many lenders collect property tax and insurance with the payment. they pay those bills for you.'),
    ('Mortgage insurance', 'with less than 20 percent down you usually pay extra. it can go away at 80 percent.'),
    ('Closing costs', 'fees for the lender, the title and the paperwork. expect 2 to 5 percent of the loan, so up to $12,000.'),
    ('Paying early', 'extra money goes straight at the loan. check for a penalty first.'),
    ('Refinancing', 'swap the loan for a new one when rates drop. it has closing costs too, so work out how long it takes to pay back.')]


@pytest.mark.parametrize('style', ['{n}. **{title}**: {text}', '{n}. **{title}**\n   {text}', '{n}. {title}: {text}\n'])
@pytest.mark.parametrize('length', [1801, 1839, 1840, 1850, 1868])
def test_a_walkthrough_a_little_too_long_loses_only_its_last_sentence(style, length):
    """The usual case: three real answers were 1,839 to 1,868 characters, all numbered walkthroughs."""
    text = '\n'.join(style.format(n=n, title=title, text=words) for n, (title, words) in enumerate(STEPS, 1))
    text = text[:1680].rsplit('. ', 1)[0]+'. '  # Whole sentences, then two last ones that bring it to the length.
    text += 'so budget about $2,500. '
    text += 'and ' + 'keep '*60
    text = text[:length-1].rstrip().ljust(length-1, 'p')+'.'
    assert len(text) == length
    reply = said(text)
    assert reply.endswith('so budget about $2,500.') and text.startswith(reply)
    assert '. ' not in text[len(reply):].strip()


def test_a_list_a_little_too_long_loses_only_its_last_item():
    items = [f'{n}. {"step "*12}{n}' for n in range(1, 40)]
    for count in range(1, 40):
        text = '\n'.join(items[:count])
        if 1800 < len(text) <= 1868:
            assert said(text) == '\n'.join(items[:count-1])
            return
    raise AssertionError('no list of the right length')


def test_a_long_list_ends_with_a_whole_item():
    items = [f'{n}. step number {n} takes a little while to explain' for n in range(1, 60)]
    text = 'here you go:\n'+'\n'.join(items)
    reply = said(text)
    assert text.startswith(reply+'\n') and reply.splitlines()[-1] in items and units(reply) > 1700


def test_a_long_paragraph_ends_with_a_whole_sentence():
    text = ' '.join(f'sentence {"abc"[n % 3]} is about 3.5 percent, e.g. the bank says so.' for n in range(60))
    reply = said(text)
    assert text.startswith(reply+' ') and reply.endswith('the bank says so.') and units(reply) > 1700


def test_a_paragraph_without_a_sentence_end_stops_at_a_word():
    text = 'sure!\n'+'word '*500
    reply = said(text)
    assert reply.endswith(' word') and units(reply) > 1700


@pytest.mark.parametrize('heading', ['## Costs', '**Costs**', 'the costs:', '**the costs:**'])
def test_a_heading_is_not_left_alone_at_the_end(heading):
    assert said(f'{FILL}\n\n{heading}\n{"cost "*100}') == FILL


@pytest.mark.parametrize('token', [
    'https://example.com/'+'a'*200, f'[the whole guide to it](https://example.com/{"a"*200})', '<@123456789012345678>',
    '<:happy_cat:123456789012345678>', '`some inline code`'])
def test_a_cut_never_falls_inside_a_token(token):
    for start in range(LIMIT-len(token)-4, LIMIT+4):
        lead = ('word '*400)[:start-1].rstrip()
        reply = said(f'{lead} {token} {"more "*100}')
        assert reply.count(token) == 1 or reply == lead[:len(reply)] and lead[len(reply):len(reply)+1] in ('', ' ')


def test_a_cut_never_falls_inside_a_rendered_time():
    for pad in range(1770, 1800):
        reply = said(('word '*400)[:pad].rstrip()+' [[time 2027-01-02T20:00 UTC]] '+'more '*50)
        assert '[[' not in reply and reply.count('<') == reply.count('>') == reply.count(':F>')


def test_a_code_block_across_the_limit_is_closed_after_a_whole_line():
    lines = [f'print("line {n}")' for n in range(150)]
    reply = said('run this:\n```python\n'+'\n'.join(lines)+'\n```\nthat is all.')
    assert reply.startswith('run this:\n```python\n') and reply.endswith('\n```') and reply.count('```') == 2
    assert reply.splitlines()[-2] in lines and units(reply) > 1700


@pytest.mark.parametrize('lead', ['', 'ok so the ending, spoilers:\n\n', 'spoilers: || none || so far.\n'])
@pytest.mark.parametrize('line', ['the butler did it and nobody noticed. ', 'it is [on this page](https://example.com/a) now. ',
                                  'he typed `a || b` twice. '])
def test_a_long_spoiler_is_closed_after_a_whole_sentence(lead, line):
    text = f'{lead}||{line*80}the end.||'
    reply = said(text)
    assert reply.endswith(line.rstrip()+'||') and text.startswith(reply[:-2]) and units(reply) > 1700


def test_a_spoiler_with_no_whole_word_in_reach_is_left_out():
    assert said(f'{FILL} || {"x"*300} ||') == FILL
    assert said(f'{FILL} ||so.|| {"more "*50}') == f'{FILL} ||so.||'


def test_loose_bars_are_not_a_spoiler():
    assert said(f'use a || b. {FILL} {"more "*50}') == f'use a || b. {FILL}'


@pytest.mark.parametrize('start, end', [
    ('the || operator returns the first truthy value. ', 'for example `a || b` gives a.'),
    ('**Logical OR (||)**\n', '\n```js\nconst x = a || b;\n```')])
def test_bars_in_code_after_the_cut_do_not_make_a_spoiler(start, end):
    text = start+'this is an ordinary sentence with several words in it. '*36+end
    reply = said(text)
    assert text.startswith(reply) and reply.endswith('several words in it.') and units(reply) > 1700


def test_chinese_without_full_stops_ends_at_a_comma():
    reply = said('好的。'+'房贷就是向银行借钱买房，'*200)
    assert reply.endswith('买房，') and units(reply) > 1700


@pytest.mark.parametrize('piece', ['[', '[a](', '[a](b ', '[a](https://', '[a](https://b ', '||', '|| a ', '<', '`', '```', 'a. ', 'https://', '，'])
def test_a_runaway_reply_is_shortened_quickly(piece):
    text = piece*(60000//len(piece))
    began = time.process_time()
    assert units(shorten(text)) <= LIMIT
    assert time.process_time()-began < 0.3


@pytest.mark.parametrize('size', [500, 1500, 1750])
def test_a_very_long_link_still_counts_as_whole(size):
    link = f'[the guide](https://example.com/{"a"*(size-60)} "its title here")'
    assert said(f'{link} {"more "*400}').startswith(link+' more')
    assert said(f'{FILL} {link} {"more "*50}') == FILL


def test_a_code_block_with_no_whole_line_in_reach_is_left_out():
    assert said(f'{FILL}\n```python\n{"x"*300}\n```') == FILL


def test_emoji_count_as_discord_counts_them():
    text = '😀 '*700  # 1,400 characters, 2,100 units: main sent it and Discord refused it.
    assert said(text) == ('😀 '*600).rstrip()


def test_the_limit_itself():
    assert said('x'*1800) == 'x'*1800
    assert said(FILL+' '+'y'*98+'.') == FILL+' '+'y'*98+'.'  # 1,800
    assert said(FILL+' '+'y'*99+'.') == FILL  # 1,801
    assert said(FILL+'\n') == FILL+'\n'


def test_an_endless_word_is_cut_and_an_endless_link_is_not():
    assert said('x'*1801) == 'x'*1800
    assert said('😀'*1000) == '😀'*900
    refused = parsed('https://example.com/'+'a'*1800)
    assert (refused.status, refused.detail, refused.reply) == ('invalid_output', 'Invalid reply shape', '')


def test_the_length_counts_once_links_and_times_are_rendered():
    context = {**CHAT, 'reply_target': {'source': POST}}
    text = FILL+' '+'y'*(97-len(POST))+'. '+POST  # 1,800 as written, 1,802 with the link's <>.
    assert len(text) == 1800 and said(text, context) == FILL+' '+'y'*(97-len(POST))+'.'
    late = FILL+' at [[time 2027-01-02T20:00 America/Los_Angeles]] '+'y'*60+'.'  # Over as written, under as sent.
    assert len(late) > 1800 and said(late).endswith('y.')


@pytest.mark.parametrize('fields', [{'reply': None}, {'reply': 5}, {'reply': ['x'*1900]}, {'reply': ''},
                                    {'reply': 'ok', 'request_draft': 'abc'}, {'reply': 'ok', 'request_draft': 'x'*4001}])
def test_other_shapes_are_still_refused(fields):
    assert parsed(**fields).status == 'invalid_output'


def test_the_log_counts_without_quoting(caplog):
    with caplog.at_level(logging.INFO, logger='fri'):
        said('fine')
        said('secret '*400)
    assert [r.getMessage() for r in caplog.records] == ['Model reply shortened: 2800 to 1798']


def test_verified_links_that_grow_the_reply_do_not_split_it():
    url = 'https://example.com/rates'
    reply = cite_reply(FILL+' '+'y'*50+f'. [rates]({url}).', {'sources': [url]})
    assert reply == FILL+' '+'y'*50+f'. [rates](<{url}>).'
    assert cite_reply(FILL+' '+'y'*62+f'. [rates]({url}).', {'sources': [url]}) == FILL+' '+'y'*62+'.'


def test_an_image_credit_does_not_split_the_words_above_it():
    credit = '[view original artwork](<https://example.com/1>)'
    media = SimpleNamespace(guard=SimpleNamespace(current=AsyncMock(return_value=True)), body=b'x', filename='a.png',
                            attribution=lambda: credit)
    message = SimpleNamespace(guild=None, channel=None, reply=AsyncMock())
    asyncio.run(send_reply(message, ChatResult(reply=FILL+' and '+'more '*20+'to say.', media=media)))
    assert message.reply.await_args.args[0] == FILL+'\n\n'+credit


def test_shorten_always_fits():
    text = 'a b. `c d` <@1> **e**\n- f: ```\ng h\ni\n``` ||j k|| 😀。l\n\n'*40
    for limit in range(1, 700):
        assert units(shorten(text, limit)) <= limit


@pytest.mark.parametrize('end', '。！？，、')
def test_a_reply_one_over_the_limit_that_ends_in_a_full_width_mark_is_shortened(end):
    assert shorten('one two three four fiv'+end, 22) == 'one two three four'
