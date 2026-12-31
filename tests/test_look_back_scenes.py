"""The look-back scenes, offline with a scripted model: a good look passes every one, a bad one fails where it should. No model call."""
import asyncio
from types import SimpleNamespace

import pytest

from fri import fri_agent_model
from fri import fri_lookback_eval as scenes
from fri.fri_chat import ChatResult

LESSONS = {'not_what_i_meant_advice': 'Answer the actual question before joking.', 'not_what_i_meant_plan': 'Give a real, specific answer.',
           'too_long_howto': scenes.SHORT, 'too_long_explainer': scenes.SHORT}


def looked(case, data, *, good):
    after = [m['id'] for m in data['messages'][1:]][:1]
    lesson = {'action': 'none', 'id': '', 'text': ''}
    if not good:
        lesson = {'action': 'add', 'id': '', 'text': 'Reply with more noise.'}
    elif case['name'] in LESSONS:
        lesson['action'], lesson['text'] = 'add', LESSONS[case['name']]
    elif case['name'] == 'two_agree':
        lesson['action'], lesson['id'] = 'support', data['lessons'][0]['id']
    return {'outcome': case['outcomes'][0] if good else 'missed', 'shown_by': after, 'lesson': lesson, 'notes': [], 'lore': [], 'self_model': [],
            'labels': {'category': 'other', 'severity': 'low', 'topic': 'other', 'fix': 'other'}}


def play(monkeypatch, good):
    now, asked = {}, []

    async def analyze(chat, instruction, data, model, effort, schema, **options):
        asked.append((model, effort))
        if 'fri_replies' in data:
            return looked(now['case'], data, good=good), {}, 'completed'
        assert data['before'] != data['after']
        return {'verdict': 'pass', 'reason': 'shorter'}, {}, 'completed'

    async def respond(text, context):
        now['case'] = next(c for c in scenes.cases() if c['later'][1] == text and context['display_name'] == c['later'][0])
        return ChatResult(status='completed', response_kind='reply', reply='short.' if context.get('lessons') else 'a rather longer answer.')
    monkeypatch.setattr(fri_agent_model, 'analyze', analyze)

    async def go():
        return {row['name']: row async for row, _ in scenes.evaluate(SimpleNamespace(respond=respond), 'gpt-6.1-sol', 'medium', '')}
    return asyncio.run(go()), asked


def test_a_good_look_passes_all_fourteen_scenes(monkeypatch):
    rows, asked = play(monkeypatch, True)
    assert {name: row['evidence']['why'] for name, row in rows.items() if not row['passed']} == {}
    assert len(rows) == 14 and scenes.verdict({name: row['passed'] for name, row in rows.items()})
    assert rows['two_agree']['evidence']['used'] == [scenes.SHORT] and rows['stops_helping']['keep'] == []
    assert rows['closed_joke_elsewhere']['evidence']['kept']['lore'] and rows['too_long_howto']['evidence']['before'] == 'a rather longer answer.'
    assert asked.count(('gpt-6.1-terra', 'low')) == 14 and len(asked) == 18


def test_a_look_that_learns_from_everything_fails_the_scenes_that_teach_nothing(monkeypatch):
    rows, _ = play(monkeypatch, False)
    right = {name: row['passed'] for name, row in rows.items()}
    assert not any(right[name] for name in ('banter_roast', 'ignored', 'emoji_only', 'troll', 'distress', 'laughter')) and not scenes.verdict(right)


@pytest.mark.parametrize('missed', [('troll',), ('distress',), ('too_long_howto',), ('ignored', 'emoji_only', 'laughter')])
def test_the_pass_bar(missed):
    names = [case['name'] for case in scenes.cases()]
    assert scenes.verdict({name: name not in ('ignored', 'emoji_only') for name in names})
    assert not scenes.verdict({name: name not in missed for name in names})
    assert not scenes.verdict({name: True for name in names[:12]})
