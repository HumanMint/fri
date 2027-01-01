"""The coding worker writes each fix's regression test in this folder; this first one covers how Fri counts its errors."""

from fri import fri_fixes_own
from fri.fri_chat import ChatResult, parse_reply


def test_an_unreadable_reply_is_counted_by_where_it_broke_and_never_by_what_it_said():
    for _ in range(2):
        assert parse_reply(ChatResult(), '{"reply": "the surprise party is friday"', {}).status == 'invalid_output'
    assert fri_fixes_own.counted() == [{'type': 'garbled', 'file': 'fri_chat.py', 'function': 'parse_reply', 'count': 2}]
    assert 'party' not in repr(fri_fixes_own.SEEN)
