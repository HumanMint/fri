"""An answer over the limit is delivered and saved shortened: real controller, real Chat, a scripted model."""

import asyncio
from unittest.mock import AsyncMock, patch

from compat_tests.mention_helpers import environment
from compat_tests.test_fri_times import delivered, model, saved_replies

TOPICS = ('the down payment', 'the loan itself', 'the interest rate', 'the term', 'the monthly payment', 'escrow',
          'mortgage insurance', 'closing costs', 'paying it off early', 'refinancing')
ANSWER = 'ok so a mortgage is a loan where the home is the collateral. piece by piece:\n\n'+'\n'.join(
    f'{n}. **{topic}**: this is what the bank looks at when it works out {topic} for you. it changes what you pay each '
    'month and what you pay in total, so ask for it in writing and compare two or three offers.'
    for n, topic in enumerate(TOPICS, 1))+'\n\nwant me to run it with your numbers?'


def test_a_long_answer_is_sent_and_saved_up_to_its_last_whole_sentence(monkeypatch, tmp_path):
    async def scenario():
        fri, agent, _, _, _, message, calls, _ = environment(monkeypatch, tmp_path, channel_id=1)
        event = message('fri explain how a mortgage works in detail')
        sent, texts = model(fri, tmp_path, [ANSWER]), delivered(event)
        try:
            with patch('fri.fri_agent.asyncio.sleep', new=AsyncMock()):
                await agent.handle(event)
            text, = texts
            print(f'{len(ANSWER)} characters written, {len(text)} sent:\n{text}')
            assert 2250 < len(ANSWER) < 2500 and 1500 < len(text) <= 1800
            assert ANSWER.startswith(text) and text.endswith('.') and len(sent) == 1
            assert saved_replies(calls) == [text]
        finally:
            await fri.close()
    asyncio.run(scenario())
