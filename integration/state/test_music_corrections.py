"""A member putting right the song Gene just played for them ("not that one, X") gets X queued."""
import asyncio
from types import SimpleNamespace

from compat_tests.red import red, runtime

FIX = 'not the one, i meant join us for a bite'


@red
def test_gene_runs_a_correction_and_still_refetches_the_message():
    async def scenario():
        bot, runner, cog, claim, member, channel, calls, message = await runtime()
        member.voice = SimpleNamespace(channel=SimpleNamespace(id=8))
        message.content = FIX
        try:
            result = await runner.execute(cog, {**claim, 'request_text': FIX, 'argument': 'join us for a bite'})
            assert 'Track Enqueued' in result['output'] and len(calls) == 1
        finally:
            await bot.close()
        # Fresh runtime: play's per-user cooldown must not mask the message refetch.
        bot, runner, cog, claim, member, channel, calls, message = await runtime()
        member.voice = SimpleNamespace(channel=SimpleNamespace(id=8))
        message.content = 'never mind'  # Edited after the request: Red's fences still refuse it.
        try:
            blocked = await runner.execute(cog, {**claim, 'request_text': FIX, 'argument': 'join us for a bite'})
            assert 'edited' in blocked['blocked'] and not calls
            cog.api.assert_not_awaited()
        finally:
            await bot.close()
    asyncio.run(scenario())
