"""Something in Fri keeps failing: what it counts, when the owner gets a DM, and what that DM says."""

import asyncio
import json
import logging
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import discord
import httpx
import pytest

from compat_tests.test_fri_heartbeat import heartbeat  # noqa: F401
from fri import fri_chat, fri_own_trouble
from fri.fri_chat import ChatResult, Refused, invalid, parse_reply, parse_tool_call
from fri.fri_errors import ControllerRejected, ControllerUnavailable
from fri.fri_own_trouble import ACTIONS, DAY, ENOUGH, ENOUGH_SLIPS, GAP, check, note
from fri.fri_times import render_tree

SECRET = 'ada said the party is on friday'
DOWN = discord.HTTPException(SimpleNamespace(status=500, reason='x'), SECRET)
REFUSED = 'This turn needs a text response or action'


@pytest.fixture(autouse=True)
def clock(monkeypatch):
    now = SimpleNamespace(at=1_800_000_000.0)
    monkeypatch.setattr(fri_own_trouble, 'time', SimpleNamespace(time=lambda: now.at))
    monkeypatch.setenv('FRI_RELEASE_SHA', '16a935e'+'0'*33)
    return now


@pytest.fixture
def fri(tmp_path):
    owner = SimpleNamespace(send=AsyncMock())
    return SimpleNamespace(owner_id=10, data=tmp_path, owner=owner, get_user=lambda _: owner, fetch_user=AsyncMock())


def fail(clock, times, kind='memes', reason='KeyError', exc=None):
    """The same fault `times` times, each long enough after the last to count."""
    for _ in range(times):
        clock.at += GAP
        note(kind, reason, exc or KeyError(SECRET))


def restart():
    fri_own_trouble.SEEN.clear()
    fri_own_trouble.TOLD.clear()


def sent(fri):
    return [call.args[0].replace('\\', '') for call in fri.owner.send.await_args_list]


def counts():
    return [len(times) for times in fri_own_trouble.SEEN.values()]


def test_three_thrown_away_replies_are_told(fri, clock):
    for _ in range(3):
        asyncio.run(check(fri))
        assert not sent(fri)
        clock.at += GAP
        answer = {'reply': '', 'request_draft': None, 'response_kind': 'react', 'reaction': '👍'}
        assert parse_reply(ChatResult(), json.dumps(answer), {}).detail == REFUSED
    asyncio.run(check(fri))
    assert sent(fri) == ['something in me keeps failing: i had to throw away at least 3 replies today.\n'
                         '-# '+REFUSED+' · fri_chat.py · parse_reply · 16a935e']
    assert fri.owner.send.await_args.kwargs['suppress_embeds'] is True
    assert fri.owner.send.await_args.kwargs['allowed_mentions'].to_dict() == {'parse': []}


def test_a_failed_stage_is_told_with_where_it_broke(heartbeat, fri, clock):  # noqa: F811
    async def breaks():
        render_tree({'x': Mock(side_effect=ValueError(SECRET))}, None)
        from fri.state.privacy import clean
        clean(SimpleNamespace(strip=lambda: {}[SECRET]))
    for _ in range(3):
        clock.at += GAP
        assert not asyncio.run(heartbeat.agent.stage('memes', breaks))
    asyncio.run(check(fri))
    (_, _, file, function), = fri_own_trouble.SEEN
    assert (file, function) == ('state/privacy.py', 'clean')
    assert sent(fri) == ['something in me keeps failing: one of my background checks broke at least 3 times today.\n'
                         '-# KeyError · memes · state/privacy.py · clean · 16a935e']


def test_several_faults_share_one_message(fri, clock):
    fail(clock, 3)
    fail(clock, 3, 'reply', 'Invalid notes', Refused('Invalid notes'))
    fail(clock, 2, 'posts')
    asyncio.run(check(fri))
    assert sent(fri) == [
        'something in me keeps failing: one of my background checks broke at least 3 times today.\n'
        'also: i had to throw away at least 3 replies today.\n'
        '-# KeyError · memes · fri_chat.py · invalid · 16a935e\n-# Invalid notes · fri_chat.py · invalid · 16a935e']


def test_what_does_not_fit_one_message_is_told_later_if_it_keeps_failing(fri, clock):
    faults = [('memes', 'KeyError', 'x.py', f'{n:x>150}') for n in range(12)]
    for day in (1, 2):
        fri_own_trouble.SEEN.update({fault: [clock.at]*3 for fault in faults})  # Each still fails on the second day.
        asyncio.run(check(fri))
        assert len(sent(fri)) == day and len(fri.owner.send.await_args.args[0]) <= 2000
        assert len(json.loads((fri.data/'own-trouble.json').read_text())['faults']) == sum(t.count('-# ') for t in sent(fri))
        clock.at += DAY
    first, second = sent(fri)
    told = [line for text in (first, second) for line in text.splitlines() if line.startswith('-# ')]
    assert 1 < first.count('-# ') < len(faults)
    assert sorted(told) == sorted(f'-# KeyError · memes · x.py · {function} · 16a935e' for *_, function in faults)


def test_a_fault_counts_once_in_ten_minutes(clock):
    for step in (0, GAP-1, 1, GAP-1):
        clock.at += step
        note('memes', 'KeyError', KeyError())
    assert counts() == [2]


def test_only_the_last_day_counts(fri, clock):
    fail(clock, 2)
    clock.at += DAY-GAP  # The first is now a day old.
    note('memes', 'KeyError', KeyError())
    assert counts() == [2]
    asyncio.run(check(fri))
    fail(clock, 1, 'posts')
    fail(clock, 2, 'posts')
    clock.at += DAY  # Nothing new since, and everything counted is too old to tell.
    asyncio.run(check(fri))
    assert not sent(fri)


@pytest.mark.parametrize('reason', [*ACTIONS, 'JSONDecodeError', 'ValueError', 'KeyError'])
def test_the_models_ordinary_slips_are_told_at_six(fri, clock, reason):
    fail(clock, ENOUGH_SLIPS-1, 'reply', reason)
    asyncio.run(check(fri))
    assert not sent(fri)
    fail(clock, 1, 'reply', reason)
    asyncio.run(check(fri))
    assert 'at least 6 replies' in sent(fri)[0]


@pytest.mark.parametrize('reason', [REFUSED, 'Invalid reply shape', 'Invalid notes'])
def test_the_other_fixed_reasons_are_told_at_three(fri, clock, reason):
    fail(clock, ENOUGH, 'reply', reason)
    asyncio.run(check(fri))
    assert 'at least 3 replies' in sent(fri)[0]


def test_unreadable_json_in_a_stage_is_no_slip_of_the_model(fri, clock):
    fail(clock, ENOUGH, 'posts', 'JSONDecodeError')
    asyncio.run(check(fri))
    assert 'one of my background checks broke at least 3 times' in sent(fri)[0]


def test_one_message_a_day_and_each_fault_once_per_version_also_after_a_restart(fri, clock, monkeypatch):
    fail(clock, 3)
    asyncio.run(check(fri))
    restart()
    fail(clock, 3)
    fail(clock, 3, 'posts')
    asyncio.run(check(fri))
    assert len(sent(fri)) == 1  # The day isn't over, and the restart didn't shorten it.
    clock.at += DAY
    fail(clock, 3)
    fail(clock, 3, 'posts')
    asyncio.run(check(fri))
    assert len(sent(fri)) == 2 and 'posts' in sent(fri)[1] and 'memes' not in sent(fri)[1]
    clock.at += DAY
    fail(clock, 3)
    asyncio.run(check(fri))
    assert len(sent(fri)) == 2
    monkeypatch.setenv('FRI_RELEASE_SHA', 'b'*40)
    restart()
    fail(clock, 3)
    asyncio.run(check(fri))
    assert len(sent(fri)) == 3 and 'bbbbbbb' in sent(fri)[2]


@pytest.mark.parametrize('kept', [None, '', '{', '[]', 'null', '{"at": "x", "faults": []}', '{"at": 1}', '{"at": 1, "faults": 2}',
                                  '{"at": 1'+'0'*400+', "faults": []}', '['*5000, '{"at": 9999999999, "faults": []}'])
def test_a_missing_or_unreadable_file_starts_afresh(fri, clock, kept):
    if kept is not None:
        (fri.data/'own-trouble.json').write_text(kept)
    fail(clock, 3)
    asyncio.run(check(fri))
    assert len(sent(fri)) == 1 and len(json.loads((fri.data/'own-trouble.json').read_text())['faults']) == 1


def test_the_file_is_private_and_bounded(fri, clock):
    path = fri.data/'own-trouble.json'
    path.write_text(json.dumps({'at': 0, 'faults': [f'old {n}' for n in range(200)]}))
    fail(clock, 3)
    asyncio.run(check(fri))
    faults = json.loads(path.read_text())['faults']
    assert len(faults) == 200 and faults[0] == 'old 1' and faults[-1].endswith(' memes KeyError fri_chat.py invalid')
    assert path.stat().st_mode & 0o077 == 0


def test_a_file_that_cannot_be_saved_repeats_nothing(fri, clock, monkeypatch):
    monkeypatch.setattr(fri_own_trouble, 'private_json', Mock(side_effect=OSError('disk full')))
    fail(clock, 3)
    for _ in range(3):
        asyncio.run(check(fri))
        clock.at += GAP
    assert len(sent(fri)) == 1


@pytest.mark.parametrize('failure', ['closed', 'down', 'not found'])
def test_a_failed_message_is_tried_again_and_the_heartbeat_stays_healthy(heartbeat, clock, caplog, failure):  # noqa: F811
    agent, owner = heartbeat.agent, heartbeat.owner
    lost = {'closed': discord.Forbidden(SimpleNamespace(status=403, reason='x'), SECRET), 'down': DOWN}
    owner.send.side_effect = lost.get(failure)
    if failure == 'not found':
        heartbeat.fri.get_user = lambda _: None
        heartbeat.fri.fetch_user = AsyncMock(side_effect=discord.NotFound(SimpleNamespace(status=404, reason='x'), SECRET))
    tries = heartbeat.fri.fetch_user if failure == 'not found' else owner.send
    fail(clock, 3)
    for expected, step in ((1, GAP-1), (1, 1), (2, 0)):
        asyncio.run(agent.heartbeat.coro(agent))
        assert agent.heartbeat_status == 'ok' and agent.stages['own_trouble']['error'] is None
        assert tries.await_count == expected and not (heartbeat.fri.data/'own-trouble.json').exists()
        clock.at += step
    assert 'Own trouble not told or not saved: ' in caplog.text and SECRET not in caplog.text
    owner.send.side_effect, heartbeat.fri.get_user = None, lambda _: owner
    owner.send.reset_mock()
    clock.at += GAP
    asyncio.run(agent.heartbeat.coro(agent))
    owner.send.assert_awaited_once()


@pytest.mark.parametrize('failure', [None, DOWN])
def test_a_clock_two_seconds_back_sends_nothing_more(fri, clock, failure):
    fri.owner.send.side_effect = failure
    fail(clock, 3)
    asyncio.run(check(fri))
    fri_own_trouble.SEEN['posts', 'KeyError', 'x.py', 'y'] = [clock.at-DAY/2]*3  # Another one is ready at once.
    clock.at -= 2
    asyncio.run(check(fri))
    assert len(sent(fri)) == 1


def test_a_fault_counts_again_after_the_clock_went_two_hours_back(clock):
    fail(clock, 1)
    clock.at -= 7200
    fail(clock, 2)
    assert counts() == [3]


@pytest.mark.parametrize('error', [
    ControllerUnavailable('x'), ControllerRejected('x', 400), TimeoutError(), ConnectionResetError(), httpx.ReadTimeout('x'),
    DOWN, discord.ClientException('x')])
def test_outside_trouble_never_counts(heartbeat, error):  # noqa: F811
    assert not asyncio.run(heartbeat.agent.stage('memes', AsyncMock(side_effect=error)))
    assert not counts()


def test_its_own_stage_never_counts(heartbeat):  # noqa: F811
    assert not asyncio.run(heartbeat.agent.stage('own_trouble', AsyncMock(side_effect=KeyError('x'))))
    assert not counts()


def test_it_runs_last_and_asks_the_controller_nothing(heartbeat, clock):  # noqa: F811
    agent = heartbeat.agent
    asyncio.run(agent.heartbeat.coro(agent))
    assert list(agent.stages)[-1] == 'own_trouble'
    asked = heartbeat.fri.api.await_count
    fail(clock, 3)
    asyncio.run(check(heartbeat.fri))
    heartbeat.owner.send.assert_awaited_once()
    assert heartbeat.fri.api.await_count == asked


def test_nothing_private_reaches_the_message_the_log_or_the_file(heartbeat, fri, clock, caplog):  # noqa: F811
    caplog.set_level(logging.DEBUG)

    async def breaks(said=SECRET):
        try:
            raise RuntimeError(said)
        except RuntimeError as exc:
            raise KeyError(said, {'message': said}) from exc
    for _ in range(ENOUGH_SLIPS):
        clock.at += GAP
        asyncio.run(heartbeat.agent.stage('memes', breaks))
        parse_reply(ChatResult(), SECRET, {})
        parse_reply(ChatResult(), json.dumps({'reply': SECRET, 'request_draft': None, 'response_kind': SECRET}), {})
        parse_tool_call(ChatResult(), SECRET, {'x': SECRET}, 'call', {'actions': {}})
        invalid(ChatResult(), ValueError(SECRET))
    assert len(counts()) == 5
    asyncio.run(check(fri))
    text, = sent(fri)
    assert text.count('-# ') == 5
    for place in (text, caplog.text, (fri.data/'own-trouble.json').read_text(), repr(fri_own_trouble.SEEN)):
        assert SECRET not in place


def test_the_models_slips_are_still_reasons_replies_are_refused_with():
    source = Path(fri_chat.__file__).read_text()
    assert all(f"Refused('{reason}')" in source for reason in ACTIONS)
