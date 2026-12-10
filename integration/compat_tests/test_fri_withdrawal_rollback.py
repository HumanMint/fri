"""Withdrawals across a rollback of Gene or Fri (fri #224's pre-release review).

Against the real controller. With the paired one, a Gene rolled back to the live release is answered as that release
answers: no withdrawal-sources or saved-turn-withdrawal in its contract, a 422 for fields it doesn't know, no by-ID
endpoint. With a genuinely older controller (offline-checks with GENE_SHA set to it), its own answers are used.

B1. Gene rolls back while Fri runs: a withdrawal it refuses for its shape is sent again as it takes them, after Fri
    reads its contract again, and none is dropped for a refusal: it stays held back until the controller takes it.
B2. A withdrawal left on disk by an earlier process is replayed only to a controller offering the revision guard
    (withdrawal-sources). Any other one may have outlived the member's erasure by a rolled-back Fri, so it's dropped.
"""
import asyncio

import pytest

from compat_tests.test_fri_saved_withdrawal import SAVED
from compat_tests.test_fri_turn_withdrawal import MARKER, WITHDRAW, saved, settled, world
from compat_tests.test_fri_withheld_history import delete, earlier_exchange, failing, on_disk
from fri.fri_errors import ControllerRejected

SOURCES = 'withdrawal-sources'
NEWER = {SOURCES, 'saved-turn-withdrawal'}  # What the live release doesn't offer, of what these use.


@pytest.fixture(autouse=True)
def statuses(monkeypatch):
    """A refusal carries its HTTP status, as Fri.api's does (the shared harness leaves it out)."""
    from starlette.testclient import TestClient

    import compat_tests.mention_helpers as harness
    last, request = {}, TestClient.request
    def answered(self, *args, **kwargs):
        response = request(self, *args, **kwargs)
        last['status'] = response.status_code
        return response
    monkeypatch.setattr(TestClient, 'request', answered)
    monkeypatch.setattr(harness, 'ControllerRejected', lambda detail: ControllerRejected(detail, last.get('status')))


def older_controller(w):
    """Answer as the live release does, unless the controller is one already. True if it's emulated here."""
    w.attempts = None
    if SOURCES not in w.fri.capabilities:
        return False
    api, w.attempts = w.fri.api, []
    async def older(method, path, payload=None):
        if method == 'POST':
            w.attempts.append((path, payload))
        if path == '/fri/contract':
            contract = await api(method, path, payload)
            return {**contract, 'capabilities': [c for c in contract['capabilities'] if c not in NEWER]}
        if path == WITHDRAW and {'deleted', 'revision'} & set(payload or {}):
            raise ControllerRejected('[{"type": "extra_forbidden"}]', 422)  # As its extra='forbid' model answers.
        if path == SAVED:
            raise ControllerRejected('Not Found', 404)
        return await api(method, path, payload)
    w.fri.api = older
    return True


def attempts(w, path):
    """Every request Fri made to `path`, refused ones too (the emulation refuses before the harness records)."""
    made = w.attempts if getattr(w, 'attempts', None) is not None else w.calls
    return [payload for p, payload in made if p == path]


def calls(w, path):
    return [payload for p, payload in w.calls if p == path]




@pytest.mark.parametrize('status', [403, 404])
def test_a_refused_withdrawal_is_never_dropped(monkeypatch, tmp_path, status):
    """Refused however it's sent: it stays queued, and held back, past the hour."""
    async def scenario():
        w = await world(monkeypatch, tmp_path)
        try:
            earlier = await earlier_exchange(w)
            api = w.fri.api
            async def refusing(method, path, payload=None):
                if path == WITHDRAW:
                    raise ControllerRejected('refused', status)
                return await api(method, path, payload)
            w.fri.api = refusing
            await delete(w, earlier)
            assert str(earlier.id) in w.agent.saved_turns.pending
            monkeypatch.setattr('fri.fri_turn_withdrawal.MARKED_SECONDS', 0)
            w.requests.clear()
            await w.agent.handle(w.said('fri hi'))
            assert w.requests and MARKER not in str(w.requests)  # Still held back.
            w.fri.api = api
            w.agent.saved_turns.retry()
            await settled(w)
            assert MARKER not in saved(w) and not w.agent.saved_turns.pending
        finally:
            await w.fri.close()
    asyncio.run(scenario())






def test_a_withdrawal_left_on_disk_is_replayed_with_its_revision_where_the_guard_is(monkeypatch, tmp_path):
    async def scenario():
        from fri.fri_turn_withdrawal import SavedTurns
        w = await world(monkeypatch, tmp_path)
        if SOURCES not in w.fri.capabilities:
            pytest.skip('needs a controller offering '+SOURCES)
        try:
            earlier = await earlier_exchange(w)
            state = failing(w, WITHDRAW)
            await delete(w, earlier)
            state['down'] = False
            w.calls.clear()
            w.agent.saved_turns = SavedTurns(w.agent)  # Started again against the same controller.
            w.agent.saved_turns.retry()
            await settled(w)
            assert [payload.get('revision') for payload in calls(w, WITHDRAW)] == [0]
            assert MARKER not in saved(w) and str(earlier.id) not in on_disk(tmp_path)
        finally:
            await w.fri.close()
    asyncio.run(scenario())


def test_an_ordinary_withdrawal_sends_as_before(monkeypatch, tmp_path):
    """Guard: with the controller Fri started against, one call, the shape it offers, no contract read again."""
    async def scenario():
        w = await world(monkeypatch, tmp_path)
        try:
            earlier = await earlier_exchange(w)
            w.calls.clear()
            await delete(w, earlier)
            assert len(calls(w, WITHDRAW)) == 1 and not calls(w, '/fri/contract')
            assert MARKER not in saved(w)
        finally:
            await w.fri.close()
    asyncio.run(scenario())


# Sol round 1 of fri #250.

def older_from_the_start(w):
    """A Gene rolled back before Fri started: Fri reads its contract, so it knows no withdrawal-sources."""
    emulated = older_controller(w)
    w.fri.capabilities = w.fri.capabilities-NEWER
    return emulated




def erased_ids(w, user='20'):
    with w.store.connection() as db:
        return db.execute('SELECT count(*) FROM chat_turn_withdrawals WHERE user_id=?', (user,)).fetchone()[0]








# Sol round 2 of fri #250: an entry rebuilt from one an earlier process left keeps where it came from.

async def restored_edit(w, monkeypatch):
    """An edit's withdrawal timed out and was left on disk; the member erased through an older Fri (the file stays);
    Fri started again remembering the newer controller, which then rolled back."""
    from compat_tests.test_fri_saved_withdrawal import edit, edited
    from fri.fri_turn_withdrawal import SavedTurns
    started = w.fri.capabilities | NEWER
    earlier = await earlier_exchange(w)
    state = failing(w, WITHDRAW)
    await edit(w, edited(earlier))
    assert str(earlier.id) in on_disk(tmp_path_of(w))
    w.store.personal_control('20', 'disable')
    state['down'] = False
    w.agent.saved_turns = SavedTurns(w.agent)
    w.fri.capabilities = started
    older_controller(w)
    w.fri.capabilities = started  # Remembered from its start.
    w.calls.clear()
    if w.attempts is not None:
        w.attempts.clear()
    return earlier


def tmp_path_of(w):
    return w.fri.data


# Sol round 3 of fri #250: what an earlier process left is the earlier process's, whatever the file says.

BAD_TIMES = {'NaN': 'NaN', 'inf': 'Infinity', '-inf': '-Infinity', 'huge int': '1'+'0'*400,
             'more digits than ints parse': '1'+'0'*5000, 'string': '"yesterday"', 'negative': '-5',
             'future': '99999999999', 'missing': None}


def left_on_disk(tmp_path, entries):
    """withdrawals.json as text, values written as given (JSON's NaN and Infinity included)."""
    rows = []
    for mid, (user, queued) in entries.items():
        fields = [f'"scope": {{"guild_id": "123", "channel_id": "1", "conversation_id": "public:1", "user_id": "{user}"}}',
                  '"revision": 0', '"deleted": true', '"tries": 1', '"due": 0']
        if queued is not None:
            fields.append(f'"queued_at": {queued}')
        rows.append(f'"{mid}": {{{", ".join(fields)}}}')
    (tmp_path/'withdrawals.json').write_text('{"pending": {'+', '.join(rows)+'}}')


# Sol round 4 of fri #250: an unreadable record is never empty.

DEEP = '['*100000+']'*100000


async def pending_on_disk(w, tmp_path):
    """A genuine withdrawal left on disk: an exchange holding the marker, its message deleted while the controller
    timed out."""
    earlier = await earlier_exchange(w)
    state = failing(w, WITHDRAW)
    await delete(w, earlier)
    state['down'] = False
    assert str(earlier.id) in on_disk(tmp_path)
    return earlier


def history(w):
    """Saved exchanges the last model request carried: every message before its own is one side of one."""
    return len(w.requests[-1]['input'])-1


async def next_request(w):
    w.requests.clear()
    await w.agent.handle(w.said('fri hi'))
    assert w.requests
    return str(w.requests)


BROKEN = {'cut off': lambda kept: kept[:len(kept)//2], 'not json': lambda kept: '{"pending": {'+'x'*50+'}}',
          'pending not a list of entries': lambda kept: '{"pending": [1, 2, 3]}',
          'a skipped value not json': lambda kept: kept[:-1]+', "junk": '+'['*16+'1 2'+']'*16+'}'}


def module_clock(monkeypatch, seconds):
    """The withdrawal queue's own clock `seconds` on, and nothing else's: only how long it holds back changes."""
    import time

    import fri.fri_turn_withdrawal as withdrawal
    now = withdrawal.time.time
    monkeypatch.setattr(withdrawal, 'time', type('Clock', (), {'time': staticmethod(lambda: now()+seconds),
                                                               'monotonic': staticmethod(time.monotonic)}))


@pytest.mark.parametrize('broken', list(BROKEN))
def test_an_unreadable_record_fails_closed_until_the_longest_horizon_has_passed(monkeypatch, tmp_path, broken):
    """Nothing in it can be trusted: Fri still starts and answers, but with no saved context at all, across restarts,
    for as long as anything a withdrawal protects can be kept (a note's 90 days). The record is set aside unread, so
    nothing overwrites it."""
    async def scenario():
        import fri.fri_turn_withdrawal as withdrawal
        from fri.fri_turn_withdrawal import SavedTurns
        w = await world(monkeypatch, tmp_path)
        try:
            await pending_on_disk(w, tmp_path)
            await w.agent.handle(w.said('fri and lunch?'))  # Another saved exchange, nothing withdrawn.
            text = BROKEN[broken]((tmp_path/'withdrawals.json').read_text())
            (tmp_path/'withdrawals.json').write_text(text)
            monkeypatch.setattr(withdrawal, 'MARKED_SECONDS', 0)
            w.agent.saved_turns = SavedTurns(w.agent)
            assert MARKER not in await next_request(w) and history(w) == 0  # No saved history at all.
            aside = sorted(tmp_path.glob('withdrawals.unreadable-*.json'))
            assert len(aside) == 1 and aside[0].read_text() == text  # Set aside as it was, unread.
            assert withdrawal.CLOSED_SECONDS == max(withdrawal.KEPT_SECONDS, withdrawal.NOTED_SECONDS)
            w.agent.saved_turns = SavedTurns(w.agent)  # Another start: still closed.
            assert MARKER not in await next_request(w) and history(w) == 0
            module_clock(monkeypatch, 8*86400)  # Past a week: a note it protected can still be kept.
            w.agent.saved_turns = SavedTurns(w.agent)
            assert MARKER not in await next_request(w) and history(w) == 0
            module_clock(monkeypatch, withdrawal.CLOSED_SECONDS)  # Past the longest horizon.
            w.agent.saved_turns = SavedTurns(w.agent)
            await next_request(w)
            assert history(w) > 0 and not (tmp_path/'withdrawals.closed.json').exists()
        finally:
            await w.fri.close()
    asyncio.run(scenario())


def test_memory_views_show_nothing_saved_while_closed(monkeypatch, tmp_path):
    async def scenario():
        from compat_tests.test_fri_member_profiles import DM, GENERAL, note
        from compat_tests.test_fri_member_profiles import world as profiles
        from fri.fri_turn_withdrawal import SavedTurns
        w = profiles(monkeypatch, tmp_path)
        try:
            await w.say(GENERAL, 'fri i like lavender bicycles', 'noted', note('i like lavender bicycles', 'hobbies'))
            (tmp_path/'withdrawals.json').write_text('{"pending": {')
            w.fri.agent.saved_turns = SavedTurns(w.fri.agent)
            dm, _, _ = await w.say(DM, 'what do you remember about me')
            assert 'lavender' not in dm.reply
        finally:
            await w.fri.close()
    asyncio.run(scenario())


# Sol round 5 of fri #250: the closed state is durable before any other write, and lasts the longest horizon.

PADDING = 16*2**20+1  # Past the size the reader used to stop at.
CLOSED = 'withdrawals.closed.json'


def padded(tmp_path):
    """The valid record as it stands, padded past 16 MB with whitespace and an unused field, as main reads it."""
    import json
    path = tmp_path/'withdrawals.json'
    text = path.read_text()
    path.write_text(text[:-1]+', "unused": "'+'x'*(PADDING//2)+'"'+' '*(PADDING//2)+'}')
    assert json.loads(path.read_text())['pending'] == json.loads(text)['pending']


def renames(monkeypatch, times=None):
    """Path.rename fails `times` times (always, for None), as a full disk or a permission change would."""
    import pathlib
    left, real = [times], pathlib.Path.rename
    def rename(self, target):
        if left[0] is None or left[0] > 0:
            if left[0] is not None:
                left[0] -= 1
            raise PermissionError('injected')
        return real(self, target)
    monkeypatch.setattr(pathlib.Path, 'rename', rename)


def reads(monkeypatch, path, times=1):
    """Opening `path` fails `times` times, as a transient I/O error would."""
    import pathlib
    left, real = [times], pathlib.Path.open
    def opening(self, *args, **kwargs):
        if self == path and left[0] > 0:
            left[0] -= 1
            raise OSError(5, 'injected')
        return real(self, *args, **kwargs)
    monkeypatch.setattr(pathlib.Path, 'open', opening)


def markers(monkeypatch):
    """Writing the closed marker fails, as a full disk would."""
    import fri.fri_turn_withdrawal as withdrawal
    real = withdrawal.private_json
    def writing(path, data):
        if path.name == CLOSED:
            raise OSError(28, 'injected')
        return real(path, data)
    monkeypatch.setattr(withdrawal, 'private_json', writing)


async def kept_pending(w, tmp_path, monkeypatch):
    """A withdrawal left on disk whose controller keeps timing out, so only Fri holds its exchange back."""
    import fri.fri_turn_withdrawal as withdrawal
    earlier = await pending_on_disk(w, tmp_path)
    failing(w, WITHDRAW)
    monkeypatch.setattr(withdrawal, 'MARKED_SECONDS', 0)  # Only the record (or the closed state) holds it back.
    return earlier


def later(monkeypatch, seconds):
    """Fri's, Gene's and Discord's clocks `seconds` on: time.time everywhere here, and new messages' IDs."""
    import datetime as dt
    import time

    import discord
    now, snowflake = time.time, discord.utils.time_snowflake
    monkeypatch.setattr(time, 'time', lambda: now()+seconds)
    monkeypatch.setattr(discord.utils, 'time_snowflake',
                        lambda when, high=False: snowflake(when+dt.timedelta(seconds=seconds), high=high))


def sourced_note(w):
    """A preference learned from a message whose exchange is gone since: only the note holds its words."""
    from compat_tests.test_fri_withheld_history import LIKE
    said = w.said(LIKE)
    source = {'kind': 'discord_message', 'id': str(said.id), 'user_id': '20', 'channel_id': '1', 'guild_id': '123',
              'display_name': 'member'}
    w.store.save_chat('123', 'public:1', '20', 0, LIKE, 'okay', 'model', 'high', source=source, provenance=[],
                      notes=[{'category': 'hobbies', 'evidence': LIKE}])
    with w.store.connection() as db:
        db.execute('DELETE FROM chat_turns')
    return said


async def asked(w):
    w.requests.clear()
    await w.agent.handle(w.said('fri what do i like'))
    assert w.requests
    return str(w.requests)

