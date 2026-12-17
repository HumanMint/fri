import asyncio
from types import SimpleNamespace

import pytest

from fri.fri_addressing import addressed_text, named


@pytest.mark.parametrize('text', [
    'open mon-fri', 'fri-sun only', 'MON-FRI', 'see you this fri', 'next fri works', 'last fri was wild',
    'This Fri then', 'NEXT FRI', 'mon-fri-sat', 'free next  fri?', 'this\nfri'])
def test_a_day_range_or_this_fri_is_not_the_name(text):
    assert not named(text)


@pytest.mark.parametrize('text', [
    'fri', 'hey fri', 'yo fri,', 'fri?', 'ok fri', "what's going on fri", 'come on fri', 'thanks fri',
    'Fri', 'what do you think, Fri?', 'can fri help with this', 'this is fri', 'next, fri',
    'that was a blast fri', 'fri- can you help?', 'lmao fri-'])
def test_the_name_still_wakes_fri(text):
    assert named(text)


@pytest.mark.parametrize('text,expected', [('store hours mon-fri', None), ('free this fri?', None),
                                           ('yo fri, open mon-fri?', 'yo fri, open mon-fri?')])
def test_a_day_range_is_not_an_invitation(text, expected):
    message = SimpleNamespace(content=text, mentions=[], reference=None)
    assert asyncio.run(addressed_text(message, 99)) == expected

