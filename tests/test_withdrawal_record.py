"""Pending-withdrawals JSON record reader: validates entries, rejects malformed files, bounds capacity."""

import io
import json

import pytest

from fri.fri_turn_withdrawal import MOST, Unreadable, read_record

GOOD = {'guild_id': '123', 'channel_id': '1', 'conversation_id': 'public:1', 'user_id': '40'}


def test_read_record_parses_valid_holds_and_drops_invalid_entries():
    payload = {'pending': {
        '10': {'scope': GOOD, 'revision': 3, 'deleted': True, 'queued_at': 1700000000},
        '11': {'hold': True, 'queued_at': 1700000001},
        '12': {'scope': {'guild_id': '123'}},  # incomplete scope -> None
        'not-an-id': {'hold': True},
    }}
    found = read_record(io.StringIO(json.dumps(payload)))
    assert found == {
        '10': {'scope': GOOD, 'revision': 3, 'deleted': True, 'queued_at': 1700000000},
        '11': {'hold': True, 'queued_at': 1700000001},
        '12': None,
    }


@pytest.mark.parametrize('text', ['', '{', '[]', '{}', '{"pending": []}', '{"pending": 1}', '{"pending": {}} trailing'])
def test_read_record_rejects_unreadable_json(text):
    with pytest.raises(Unreadable):
        read_record(text)


def test_read_record_caps_entries_and_reports_overflow():
    entries = {str(1000 + i): {'scope': GOOD, 'revision': 0, 'queued_at': 1700000000 + i} for i in range(2*MOST + 5)}
    overflow = {}
    found = read_record(json.dumps({'pending': entries}), overflow)
    assert len(found) == MOST
    assert overflow['dropped'] == MOST + 5
    assert overflow['unknown'] is False and overflow['latest'] == 1700000000 + MOST + 4
