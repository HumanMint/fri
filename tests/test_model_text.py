import hashlib
import json
import time
import unicodedata

import pytest

from fri.privacy import RAW, model_json

HIDDEN = {
    '​': 'zero-width space', '‍': 'zero-width joiner', '⁠': 'word joiner', '﻿': 'BOM',
    '‮': 'right-to-left override', '⁦': 'bidi isolate', '­': 'soft hyphen',
    '\U000e0041': 'tag letter A', '\U000e007f': 'cancel tag', ' ': 'line separator',
    ' ': 'paragraph separator', '\x7f': 'delete', '\x85': 'next line', '\ud800': 'lone surrogate',
    '': 'private use', '\U0010ffff': 'noncharacter', '͏': 'combining grapheme joiner',
    'ㅤ': 'hangul filler', '︁': 'variation selector 2', '\U000e0100': 'variation selector 17',
    '\u2800': 'braille blank', '\U0001d159': 'null notehead', '\ufffc': 'object replacement',
    '\u303f': 'half fill space', '\U00013441': 'hieroglyph blank', '\U00016fe4': 'khitan filler',
    '\u00a0': 'no-break space', '\u2002': 'en space', '\u200a': 'hair space', '\u3000': 'ideographic space',
}


@pytest.mark.parametrize('char', HIDDEN, ids=HIDDEN.values())
def test_invisible_characters_stay_escaped(char):
    text = model_json({'message': 'a'+char+'b'})
    assert char not in text and json.dumps(char)[1:-1] in text
    assert json.loads(text) == {'message': 'a'+char+'b'}


@pytest.mark.parametrize('value', ['👍🏽', '❤', '🫠🧂🪦', '오늘 진짜 피곤하다 ㅋㅋ 😭'])
def test_emoji_and_korean_reach_the_model_as_written(value):
    text = model_json({'message': value})
    assert text == '{"message": "'+value+'"}'
    assert json.loads(text) == {'message': value}


@pytest.mark.parametrize('value', ['it’s “fine”', 'café', 'مُحَمَد', '¯\\_(ツ)_/¯', '☺', '🇰🇷'])
def test_other_text_stays_escaped_as_before(value):
    # Other scripts and symbols have lookalikes; the model reads them as json.dumps always wrote them.
    assert model_json({'message': value}) == json.dumps({'message': value})


@pytest.mark.parametrize('value,expected', [
    ('❤\ufe0f', '"❤\\ufe0f"'), ('☺\ufe0e', '"\\u263a\\ufe0e"'),
    ('1\ufe0f\u20e3', '"1\\ufe0f\\u20e3"'), ('❤\ufe0f\ufe0e', '"❤\\ufe0f\\ufe0e"'),
    ('🏳\ufe0f\u200d🌈', '"\\ud83c\\udff3\\ufe0f\\u200d🌈"'), ({'❤\ufe0f': 1}, '{"❤\\ufe0f": 1}'),
    ('\U000e0100'*2, '"\\udb40\\udd00\\udb40\\udd00"'), ('한\u0301', '"한\\u0301"'),
])
def test_every_variation_selector_stays_escaped(value, expected):
    # Even an emoji's own selector often changes nothing visible (👍 vs 👍️), so selector presence
    # could spell hidden bits across a row of identical-looking emoji.
    assert model_json(value) == expected
    assert json.loads(model_json(value)) == value


# sha256 of the comma-joined uppercase hex code points with Emoji_Presentation in Unicode 14.0's
# emoji-data.txt (file sha256 c2076a1b5743c5ab2f6ee8ce82ffe866a4cc3b74c91aa2c3e02f5d080da22e53),
# minus the regional indicators U+1F1E6-U+1F1FF: 1,159 code points.
EMOJI = '934d5277c0da21b8716b9a6f4d46ea39babe8f0f133e3bd5d30d495817c710e1'


def test_the_raw_list_is_exactly_the_pinned_policy():
    raw = {cp for cp in range(0x80, 0x110000) if RAW.match(chr(cp))}
    korean = {*range(0x3131, 0x3164), *range(0xac00, 0xd7a4), 0x2764}  # Modern jamo, syllables and ❤.
    emoji = sorted(raw - korean)
    assert korean <= raw and len(emoji) == 1159
    assert hashlib.sha256(','.join(f'{cp:X}' for cp in emoji).encode()).hexdigest() == EMOJI
    assert {unicodedata.category(chr(cp)) for cp in raw} <= {'Lo', 'So', 'Sk', 'Sm'}


def test_text_round_trips_as_it_does_through_json_dumps():
    # Adjacent lone surrogates pair up on loading either way.
    value = ''.join(map(chr, [*range(0x10000), *range(0x10000, 0x110000, 17)]))
    text = model_json(value)
    assert json.loads(text) == json.loads(json.dumps(value)) and text.encode()


def test_a_long_message_costs_linear_time():
    value = {'message': 'fri '+'\u0651'*3996+'👍'*4000}
    started = time.perf_counter()
    text = model_json(value)
    assert time.perf_counter()-started < 0.2
    assert text.count('\\u0651') == 3996 and json.loads(text) == value


def test_structure_and_quotes_are_unchanged():
    value = {'a': ['"quoted"', 'back\\slash', 'line\nbreak', 1, None, True], 'nested': {'k': 'v'}}
    assert model_json(value) == json.dumps(value)


@pytest.mark.parametrize('value', [
    {3: 'a', 2.5: 'b', True: 'c', None: 'd', 'e': float('nan')},  # json.dumps' key conversion.
    [[[[]]]], ((1, 2), ('x',)), {'a': {'b': {'c': ['d', 1e100, -0.0]}}},
])
def test_traversal_matches_json_dumps(value):
    assert model_json(value) == json.dumps(value)


def test_deep_nesting_works_as_in_json_dumps():
    value = []
    for _ in range(350):
        value = [value]
    assert model_json(value) == json.dumps(value)


@pytest.mark.parametrize('value,error', [
    ({(1, 2): 'x'}, TypeError), ({'k': object()}, TypeError), ({'k': b'bytes'}, TypeError),
])
def test_unsupported_values_raise_as_in_json_dumps(value, error):
    with pytest.raises(error):
        json.dumps(value)
    with pytest.raises(error):
        model_json(value)


def test_a_circular_value_raises_as_in_json_dumps():
    value = []
    value.append(value)
    with pytest.raises(ValueError, match='Circular reference'):
        model_json(value)
