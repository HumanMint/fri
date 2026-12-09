"""A Claude fallback reply and its replayed usage stay attributed to Claude."""

import asyncio

from compat_tests.fri_reply_retention_helpers import reply_workflow
from compat_tests.red import red
from compat_tests.test_gene_controls import controls_api  # noqa: F401
from fri.fri_chat import CLAUDE_MODEL, ChatResult
from fri.fri_provider import SPOOL

CLAUDE_EFFORT = 'high'


@red
def test_claude_answer_is_recorded_under_claude(monkeypatch, tmp_path, controls_api):  # noqa: F811
    async def scenario():
        fri, _, bot, runner, _, _, _, _, message, _, requests, controls = await reply_workflow(
            monkeypatch, tmp_path, controls_api)
        message.reference = None
        message.content = 'fri you awake'
        answer = ChatResult(
            status='completed', reply='unfortunately', model=CLAUDE_MODEL, effort=CLAUDE_EFFORT,
            counters={'input_tokens': 12, 'output_tokens': 3, 'cached_input_tokens': 0,
                      'reasoning_output_tokens': None}, cost_micros=108)

        async def respond(text, context, *, ready=None):
            context['fence']['record']('claude', CLAUDE_MODEL, CLAUDE_EFFORT, answer, None)  # As Chat.respond reports each attempt.
            return answer
        fri.chat.respond = respond
        fri.capabilities |= {'model-provider'}  # Cached before Gene rolls back.
        api = fri.api
        upgraded = False

        async def report(method, path, body=None):
            if path != '/chat/usage/report' or 'provider' not in body:
                return await api(method, path, body)
            if not upgraded:
                # Replay the old endpoint's contract against the same real ledger.
                await api(method, path, {key: value for key, value in body.items()
                                         if key not in ('provider', 'cost_micros', 'failover')})
                return {'ok': True}
            await api(method, path, body)
            with controls.store.connection() as db:
                row = db.execute('SELECT provider, cost_micros FROM chat_usage_cost WHERE attempt_id=?',
                                 (body['attempt_id'],)).fetchone()
            return {'ok': True, 'metadata_stored': tuple(row) == ('claude', answer.cost_micros)}
        fri.api = report
        try:
            result = await fri.talk(123, 1, 20, message.content, 'public', event=message)
            await asyncio.gather(*fri.usage_deliveries)  # Delivered off the reply's path.
            assert (result.turn['model'], result.turn['effort']) == (CLAUDE_MODEL, CLAUDE_EFFORT)
            await fri.record_turn(result)
            usage = fri.data / 'usage'
            spooled, = (usage / SPOOL).glob('*.json')
            assert not list(usage.glob('*.json'))
            base, = controls.store.chat_usage()
            assert (base['attempts'], base['input_tokens'], base['cost_micros']) == (1, 12, None)

            upgraded = True
            await fri.flush_usage()
            assert not spooled.exists()
            reports = [body for path, body in requests if path == '/chat/usage/report']
            assert {r['attempt_id'] for r in reports} == {spooled.stem}
            replayed, = controls.store.chat_usage()
            assert (replayed['model'], replayed['effort'], replayed['provider']) == (CLAUDE_MODEL, CLAUDE_EFFORT, 'claude')
            assert (replayed['attempts'], replayed['input_tokens'], replayed['output_tokens'],
                    replayed['cost_micros']) == (1, 12, 3, answer.cost_micros)
            with controls.store.connection() as db:
                saved = db.execute('SELECT model, effort, input_tokens FROM chat_turns').fetchall()
            assert [tuple(row) for row in saved] == [(CLAUDE_MODEL, CLAUDE_EFFORT, 12)]
        finally:
            await runner.close()
            await bot.close()
            await fri.close()
    asyncio.run(scenario())
