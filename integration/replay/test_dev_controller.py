"""F-8: the dev eval's throwaway controller is the in-tree controller on a fresh database, with its own token."""

import asyncio

import httpx

from fri.evals.dev import CONTROLLER_HOST, start_controller


def reads(root):
    transport, token = start_controller(root)

    async def go():
        async with httpx.AsyncClient(transport=transport, headers={'Authorization': 'Bearer ' + token}) as client:
            base = 'http://' + CONTROLLER_HOST
            return (await client.get(base + '/status')).json(), (await client.get(base + '/agent/state')).json(), token
    return asyncio.run(go())


def test_the_dev_controller_serves_the_eval_reads_from_a_fresh_database(tmp_path):
    first, second = tmp_path / 'a', tmp_path / 'b'
    first.mkdir(), second.mkdir()
    status, state, token = reads(first)
    assert status['chat_model'] and status['chat_effort']
    assert state['config']['voice_notes'] == ''  # The fresh controller's own default, never copied from elsewhere.
    assert (first / 'controller.sqlite3').exists() and not (second / 'controller.sqlite3').exists()
    assert reads(second)[2] != token
