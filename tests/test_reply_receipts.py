"""chat_once's side of the provider seam: its full checks before a second provider (fri #418, #424), one
receipt per attempt, usage delivered off the reply's path, and the Claude latch in fri health and the owner's DMs."""

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import discord
import pytest

from fri import fri as runtime
from fri.fri_chat import ChatResult
from fri.fri_watch import Watch


@pytest.fixture
def bot(monkeypatch, tmp_path):
    monkeypatch.setattr(runtime.os, 'environ', {
        'GENE_GUILD_ID': '1', 'GENE_OWNER_ID': '10', 'GENE_WORKSHOP_CHANNEL_ID': '3',
        'GENE_FRI_TOKEN': 'synthetic-token', 'FRI_DATA': str(tmp_path / 'data'),
        'FRI_CHATGPT_AUTH': str(tmp_path / 'unused-auth.json')})
    subject = runtime.Fri()
    subject.api = AsyncMock(return_value={'ok': True})
    return subject


def context(**extra):
    return {'model': 'gpt-6.1-sol', 'effort': 'high', 'facts': [], 'turns': [], **extra}


def receipts(bot):
    return sorted((json.loads(path.read_text()) for path in (bot.data / 'usage').glob('*.json')),
                  key=lambda report: report['status'])


def fake_respond(bot, seen):
    """A plan attempt that failed over, then the full checks again, then Claude's answer: as Chat.respond runs them."""
    async def respond(text, context, *, ready=None):
        seen['context'] = dict(context)
        record = context['fence']['record']
        await ready()
        record('chatgpt', 'gpt-6.1-sol', 'high', ChatResult(status='failed', counters={'input_tokens': 0}), 'rate_limited')
        await ready()
        answer = ChatResult(status='completed', reply='ok', model='claude-opus-5-5', effort='high', provider='claude',
                            cost_micros=42, counters={'input_tokens': 5})
        record('claude', 'claude-opus-5-5', 'high', answer, None)
        return answer
    bot.chat.respond = respond


def test_each_attempt_queues_one_receipt_with_its_provider_fields(bot):
    seen = {}
    fake_respond(bot, seen)

    async def run():
        result = await bot.chat_once('hi', context(provider='claude', claude_chat_model='', fence=turn_fence()))
        await asyncio.gather(*bot.usage_deliveries)  # Delivered in the background, not before the reply returned.
        return result
    bot.flush_usage = AsyncMock()
    assert asyncio.run(run()).reply == 'ok'
    bot.flush_usage.assert_awaited()
    answered, failed = receipts(bot)
    assert answered.pop('attempt_id') != failed.pop('attempt_id')
    assert answered == {'model': 'claude-opus-5-5', 'effort': 'high', 'status': 'completed',
                        'counters': {'input_tokens': 5}, 'provider': 'claude', 'cost_micros': 42}
    assert failed == {'model': 'gpt-6.1-sol', 'effort': 'high', 'status': 'failed', 'counters': {'input_tokens': 0},
                      'provider': 'chatgpt', 'cost_micros': None, 'failover': 'rate_limited'}
    assert not (bot.data / 'usage' / 'provider').exists()
    assert seen['context']['provider'] == 'claude'


def turn_fence(**extra):
    return {'actions': None, 'shown': set(), 'turn': {'user_id': '20', 'conversation_id': 'private:20', 'guild_id': 1},
            **extra}


@pytest.mark.parametrize('fence', [
    {'erased': AsyncMock(side_effect=[False, True])},
    {'dms': iter([True, False]).__next__}])
def test_the_full_checks_before_a_second_provider_refuse_what_changed(bot, fence):
    """fri #418: an erasure or the DM switch during the first attempt stops the second one, and the
    first attempt's receipt is still kept."""
    fake_respond(bot, {})
    bot.flush_usage = AsyncMock()

    async def run():
        try:
            await bot.chat_once('hi', context(fence=turn_fence(**fence)))
        finally:
            await asyncio.gather(*bot.usage_deliveries)
    with pytest.raises((runtime.AuthorErased, runtime.GateClosed)):
        asyncio.run(run())
    assert [report['status'] for report in receipts(bot)] == ['failed']


def queue(bot):
    """One reply's receipts as the turn wrote them."""
    fake_respond(bot, {})
    asyncio.run(bot.chat_once('hi', context(fence=turn_fence())))


def reports(bot):
    return [call.args[2] for call in bot.api.await_args_list if call.args[1] == '/chat/usage/report']


def old_copies(bot):
    """The same receipts as a version before 2026-12-28 left them: a plain copy, and the full one in usage/provider/."""
    usage = bot.data / 'usage'
    (usage / 'provider').mkdir()
    for path in usage.glob('*.json'):
        report = json.loads(path.read_text())
        (usage / 'provider' / path.name).write_text(json.dumps(report))
        path.write_text(json.dumps({k: v for k, v in report.items() if k not in ('provider', 'cost_micros', 'failover')}))


@pytest.mark.parametrize('waiting', ['new', 'old'])
def test_each_waiting_receipt_is_sent_once_with_its_provider_fields(bot, waiting):
    bot.flush_usage, deliver = AsyncMock(), bot.flush_usage
    queue(bot)
    bot.flush_usage, expected = deliver, receipts(bot)
    if waiting == 'old':
        old_copies(bot)
    bot.api.side_effect = runtime.ControllerUnavailable('down')
    with pytest.raises(runtime.ControllerUnavailable):
        asyncio.run(bot.flush_usage())
    assert len(receipts(bot)) == 2  # An outage keeps them.
    bot.api = AsyncMock(return_value={'ok': True})
    asyncio.run(bot.flush_usage())
    assert sorted(reports(bot), key=lambda report: report['status']) == expected
    assert not list((bot.data / 'usage').rglob('*.json'))


def test_a_refused_old_full_copy_still_leaves_the_counters_to_count(bot):
    bot.flush_usage, deliver = AsyncMock(), bot.flush_usage
    queue(bot)
    bot.flush_usage = deliver
    old_copies(bot)

    async def api(_, path, report):
        if 'provider' in report:
            raise runtime.ControllerRejected('refused', 422)
    bot.api = AsyncMock(side_effect=api)
    asyncio.run(bot.flush_usage())
    assert [('provider' in report) for report in reports(bot)] == [True, True, False, False]
    assert receipts(bot) == [] and len(list((bot.data / 'usage' / 'provider' / 'rejected').glob('*.json'))) == 2


def test_the_owner_hears_once_a_day_that_claude_is_skipped_across_restarts(bot, monkeypatch, tmp_path):
    bot.chat.claude_off = (runtime.time.monotonic() + 600, 'auth', runtime.time.time())
    sent = []
    channel = Mock(spec=discord.DMChannel, id=5, guild=None, recipient=SimpleNamespace(id=7))
    channel.send = AsyncMock(side_effect=lambda text, **_: sent.append(text))
    owner = SimpleNamespace(create_dm=AsyncMock(return_value=channel))
    bot.get_user = lambda _: owner
    asyncio.run(bot.subscription_notice())
    asyncio.run(bot.subscription_notice())
    restarted = runtime.Fri()  # Same data directory, nothing in memory.
    restarted.chat.claude_off, restarted.get_user = bot.chat.claude_off, bot.get_user
    asyncio.run(restarted.subscription_notice())
    assert len(sent) == 1 and '(auth)' in sent[0]


def test_fri_health_shows_the_claude_latch(bot):
    bot.chat.claude_off = (runtime.time.monotonic() + 600, 'billing', runtime.time.time())
    bot.agent = None
    bot.is_ready = lambda: False
    bot.watching = None
    bot.owner_reviews = SimpleNamespace(is_running=lambda: True, failed=lambda: False)
    bot.health = SimpleNamespace(is_running=lambda: True, failed=lambda: False)
    watch = Watch(bot)
    watch.probe = AsyncMock(return_value='unreachable')
    report = asyncio.run(watch.report())
    assert '- claude: skipped after a billing failure, until <t:' in report
    bot.chat.claude_off = None
    assert '- claude:' not in asyncio.run(watch.report())
