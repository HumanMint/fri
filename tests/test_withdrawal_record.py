"""Pending-withdrawals JSON record reader: validates entries, rejects malformed files."""

import io
import json

import pytest

from fri.fri_turn_withdrawal import Unreadable, read_record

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


@pytest.mark.parametrize('text', ['', '{', '[]', '{}', '{"pending": []}', '{"pending": {}} trailing'])
def test_read_record_rejects_unreadable_json(text):
    with pytest.raises(Unreadable):
        read_record(text)
