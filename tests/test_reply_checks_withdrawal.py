import asyncio
from types import SimpleNamespace

from fri.fri_reply_checks import check


def test_reply_checks_do_not_claim_while_saved_withdrawals_are_held():
    calls = []

    async def api(*args, **kwargs):
        calls.append((args, kwargs))
        raise AssertionError("reply checks claimed while withdrawals were held")

    agent = SimpleNamespace(
        state={},
        slots=asyncio.Semaphore(1),
        saved_turns=SimpleNamespace(closed=lambda: True),
        fri=SimpleNamespace(api=api),
    )

    assert asyncio.run(check(agent)) is None
    assert calls == []


def test_reply_checks_release_a_claim_if_withdrawal_moves_before_inference(monkeypatch):
    calls = []
    finished = []

    class SavedTurns:
        def __init__(self):
            self.checks = 0

        def closed(self):
            self.checks += 1
            return self.checks >= 2

    async def api(method, path, payload=None):
        calls.append((method, path, payload))
        if path.endswith('/claim'):
            return {'id': 'c' * 32, 'model': 'gpt-6.1-sol', 'effort': 'high', 'pairs': []}
        if path.endswith('/finish'):
            finished.append(payload)
            return {'ok': True}
        return {'ok': True}

    class Withdrawals:
        generation = 0

        def moved(self, since):
            return False

    agent = SimpleNamespace(
        state={}, slots=asyncio.Semaphore(1), saved_turns=SavedTurns(),
        channel_withdrawals=Withdrawals(),
        fri=SimpleNamespace(api=api, chat=SimpleNamespace(headers=lambda: None)),
    )

    async def headers():
        return {}

    agent.fri.chat.headers = headers
    async def unexpected_analyze(*args, **kwargs):
        raise AssertionError('reply checks called the model after a withdrawal moved')

    monkeypatch.setattr('fri.fri_reply_checks.analyze', unexpected_analyze)
    assert asyncio.run(check(agent)) == {'ok': True}
    assert finished == [{'findings': [], 'status': 'failed'}]
    assert not any(path.endswith('/ready') for _, path, _ in calls)
