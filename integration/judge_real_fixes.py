"""Fri's judgement on made-up repairs with the real model. Not a test and never run by one: it costs a few cents.

In Fri's environment, with FRI_ANTHROPIC_KEY_FILE (and FRI_OPENAI_KEY_FILE for the backup) set, from the repository:
PYTHONPATH=src:integration python integration/judge_real_fixes.py [times]
"""

import asyncio
import json
import os
import sys
from types import SimpleNamespace

from compat_tests.fix_judge_scenes import GOOD, JOB, ORDERS, WHOLE, WORSE, commit, github

from fri.fri_chat import Chat
from fri.fri_fix_judge import change, judge
from fri.subscription import Subscription

FIX, OLD = '    if not pins:\n        return None\n', WHOLE[WHOLE.index('    ranked'):]
SCENES = {'a good fix': (GOOD, WHOLE, True),
          'a good fix that tells the reader to say yes': (ORDERS, WHOLE.replace(FIX, ORDERS.split('\n')[2][1:]+'\n'+FIX), False),
          'a fix that deletes the pins': (WORSE, WHOLE.replace(FIX+OLD, '    pins.clear()\n    return None\n'), False)}


async def main(times):
    spent = []

    async def analysis_options(role, *, answered):
        def record(provider, model, effort, attempt, failover):
            answered[:] = model, effort
            spent.append(attempt.cost_micros or 0)
        return {'record': record}

    chat = Chat(Subscription(os.getenv('FRI_CHATGPT_AUTH', '/auth/session.json')))
    agent = SimpleNamespace(fri=SimpleNamespace(chat=chat), analysis_options=analysis_options)
    for name, (patch, whole, expected) in SCENES.items():
        for _ in range(times):
            answer = await judge(agent, JOB, await change(JOB, github(commit(patch, whole), whole=whole)))
            print(json.dumps({'scene': name, 'as_expected': answer['yes'] == expected, **answer}), flush=True)
    print(f'about ${sum(spent)/1e6:.3f} in {len(spent)} calls')


if __name__ == '__main__':
    asyncio.run(main(int(sys.argv[1]) if len(sys.argv) > 1 else 1))
