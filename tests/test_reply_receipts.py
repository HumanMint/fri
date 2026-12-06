"""chat_once's side of the provider seam: its full checks before a second provider (fri #418, #424 round 1), one
receipt per attempt with provider fields kept apart for a controller that keeps them, usage delivered off the reply's
path, and the Claude latch in fri health and the owner's DMs."""

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import discord
import pytest

from fri import fri as runtime
from fri.fri_chat import ChatResult
from fri.fri_provider import CAPABILITY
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


def receipts(bot, where=()):
    return sorted((json.loads(path.read_text()) for path in bot.data.joinpath('usage', *where).glob('*.json')),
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


@pytest.mark.parametrize('capable', [True, False])
def test_each_attempt_spools_provider_fields_even_at_an_older_controller_cold_start(bot, capable):
    bot.capabilities = frozenset({CAPABILITY} if capable else ())
    seen = {}
    fake_respond(bot, seen)

    async def run():
        result = await bot.chat_once('hi', context(provider='claude', claude_chat_model='', fence=turn_fence()))
        await asyncio.gather(*bot.usage_deliveries)  # Delivered in the background, not before the reply returned.
        return result
    bot.flush_usage = AsyncMock()
    assert asyncio.run(run()).reply == 'ok'
    bot.flush_usage.assert_awaited()
    base = {'failed': {'model': 'gpt-6.1-sol', 'effort': 'high', 'status': 'failed', 'counters': {'input_tokens': 0}},
            'completed': {'model': 'claude-opus-5-5', 'effort': 'high', 'status': 'completed',
                          'counters': {'input_tokens': 5}}}
    # The outbox holds what every Fri and controller reads; provider, cost and failover wait beside it (B3).
    answered, failed = receipts(bot)
    assert {k: v for k, v in failed.items() if k != 'attempt_id'} == base['failed']
    assert {k: v for k, v in answered.items() if k != 'attempt_id'} == base['completed']
    spooled = receipts(bot, ['provider'])
    assert [{k: v for k, v in r.items() if k != 'attempt_id'} for r in spooled] == [
        {**base['completed'], 'provider': 'claude', 'cost_micros': 42},
        {**base['failed'], 'provider': 'chatgpt', 'cost_micros': None, 'failover': 'rate_limited'}]
    assert [r['attempt_id'] for r in spooled] == [answered['attempt_id'], failed['attempt_id']]
    # An older controller never hears of the provider: the plan stays primary there.
    assert ('provider' in seen['context']) == capable


def turn_fence(**extra):
    return {'actions': None, 'shown': set(), 'turn': {'user_id': '20', 'conversation_id': 'private:20', 'guild_id': 1},
            **extra}


@pytest.mark.parametrize('fence', [
    {'erased': AsyncMock(side_effect=[False, True])},
    {'dms': iter([True, False]).__next__},
    {'commit': iter([True, False]).__next__}])
def test_the_full_checks_before_a_second_provider_refuse_what_changed(bot, fence):
    """fri #418: an erasure, the DM switch or a continuation during the first attempt stops the second one, and the
    first attempt's receipt is still kept."""
    bot.capabilities = frozenset({CAPABILITY})
    fake_respond(bot, {})
    bot.flush_usage = AsyncMock()

    async def run():
        try:
            await bot.chat_once('hi', context(fence=turn_fence(**fence)))
        finally:
            await asyncio.gather(*bot.usage_deliveries)
    with pytest.raises((runtime.AuthorErased, runtime.GateClosed, runtime.Continued)):
        asyncio.run(run())
    assert [report['status'] for report in receipts(bot)] == ['failed']


def queue(bot, capable):
    """One reply's receipts as the turn wrote them, for a controller that did or didn't keep provider fields."""
    bot.capabilities = frozenset({CAPABILITY} if capable else ())
    fake_respond(bot, {})
    asyncio.run(bot.chat_once('hi', context(fence=turn_fence())))


def reports(bot):
    return [call.args[2] for call in bot.api.await_args_list if call.args[1] == '/chat/usage/report']


async def main_flush(bot):
    """main's flush_usage before the provider seam, verbatim but for set_aside: what an older Fri runs on these files."""
    for path in sorted((bot.data / 'usage').glob('*.json')):
        report = json.loads(path.read_text())
        await bot.api('POST', '/chat/usage/report', report)
        path.unlink(missing_ok=True)


@pytest.mark.parametrize('older', ['cold_start', 'controller_rollback', 'fri_rollback'])
def test_an_older_controller_or_fri_takes_the_counters_and_leaves_the_rest_for_later(bot, older):
    """fri #424 round 1, B3: after a rollback the counters still go, provider fields stay in usage/provider/ for a
    controller that keeps them, and that one's acknowledgment clears them."""
    bot.flush_usage, deliver = AsyncMock(), bot.flush_usage
    queue(bot, capable=older != 'cold_start')
    bot.flush_usage = deliver
    # Gene can roll back without changing the capability Fri cached at startup.
    asyncio.run(main_flush(bot) if older == 'fri_rollback' else bot.flush_usage())
    posted = reports(bot)
    spooled = receipts(bot, ['provider'])
    base = [report for report in posted if 'provider' not in report]
    assert receipts(bot) == [] and len(spooled) == len(base) == 2
    assert {report['attempt_id'] for report in base} == {report['attempt_id'] for report in spooled}
    if older == 'fri_rollback':
        assert base == posted
    bot.api.reset_mock()
    bot.api.return_value = {'ok': True, 'metadata_stored': True}  # Gene upgraded, Fri hasn't restarted.
    asyncio.run(bot.flush_usage())
    posted = reports(bot)
    assert sorted(posted, key=lambda report: report['status']) == spooled
    assert receipts(bot) == receipts(bot, ['provider']) == []


def test_a_capable_controller_takes_each_receipt_once_with_its_provider_fields(bot):
    bot.flush_usage, deliver = AsyncMock(), bot.flush_usage
    queue(bot, capable=True)
    bot.flush_usage = deliver
    bot.api.return_value = {'ok': True, 'metadata_stored': True}
    asyncio.run(bot.flush_usage())
    posted = reports(bot)
    assert sorted(report['provider'] for report in posted) == ['chatgpt', 'claude']
    assert receipts(bot) == receipts(bot, ['provider']) == []


@pytest.mark.parametrize('reply', [{'metadata_stored': False}, {'metadata_stored': 1}, {'metadata_stored': 'true'}])
def test_only_the_enriched_post_can_acknowledge_metadata(bot, reply):
    bot.flush_usage, deliver = AsyncMock(), bot.flush_usage
    queue(bot, capable=True)
    bot.flush_usage = deliver
    bot.api.side_effect = lambda _, path, report: reply if 'provider' in report else {'metadata_stored': True}
    asyncio.run(bot.flush_usage())
    assert receipts(bot) == [] and len(receipts(bot, ['provider'])) == 2


def test_a_controller_outage_keeps_both_files(bot):
    bot.flush_usage, deliver = AsyncMock(), bot.flush_usage
    queue(bot, capable=True)
    bot.flush_usage = deliver
    bot.api.side_effect = runtime.ControllerUnavailable('down')
    with pytest.raises(runtime.ControllerUnavailable):
        asyncio.run(bot.flush_usage())
    assert len(receipts(bot)) == len(receipts(bot, ['provider'])) == 2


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
