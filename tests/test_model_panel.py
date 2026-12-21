"""The owner's chat model panel: Discord's row limits and the reply provider menu, on the real view."""

import asyncio
from collections import Counter
from types import SimpleNamespace

import discord
import pytest

from fri.fri_panel import ChatModelsView

CHOICES = [('ChatGPT plan', 'chatgpt'), ('Claude API, automatic', 'automatic'),
           ('Claude Opus 5.6', 'claude-opus-5-6'), ('Claude Sonnet 5.6', 'claude-sonnet-5-6'),
           ('Claude Opus 5.5', 'claude-opus-5-5'), ('Claude Sonnet 5.5', 'claude-sonnet-5-5')]


def panel(models=1, page=0, provider='claude', claude=''):
    names = [f'gpt-synthetic-{number}' for number in range(models)]
    state = {'models': names, 'selected': names[0], 'effort': 'high', 'settings_version': 1,
             'model_provider': provider, 'claude_chat_model': claude}

    async def build():  # A view needs a running loop.
        return ChatModelsView(SimpleNamespace(), 20, state, page)
    return asyncio.run(build())


@pytest.mark.parametrize('models,page,buttons', [(1, 0, []), (60, 0, ['Next']), (60, 1, ['Previous', 'Next']),
                                                 (60, 2, ['Previous'])])
def test_every_row_fits_and_the_pages_can_be_turned(models, page, buttons):
    view, widths = panel(models, page), Counter()
    for item in view.children:
        widths[item.row] += 5 if isinstance(item, discord.ui.Select) else 1
    assert max(widths.values()) <= 5 and set(widths) <= set(range(5))
    assert [item.label for item in view.children if getattr(item, 'label', None) in ('Previous', 'Next')] == buttons


@pytest.mark.parametrize('models', [1, 60])
@pytest.mark.parametrize('provider,claude,stored', [
    ('chatgpt', '', 'chatgpt'), ('chatgpt', 'claude-opus-5-6', 'chatgpt'), ('claude', '', 'automatic'),
    ('claude', 'claude-opus-5-6', 'claude-opus-5-6'), ('claude', 'claude-sonnet-5-5', 'claude-sonnet-5-5')])
def test_the_provider_menu_offers_each_model_and_marks_the_stored_one(models, provider, claude, stored):
    [menu] = [item for item in panel(models, provider=provider, claude=claude).children
              if getattr(item, 'placeholder', None) == 'Reply provider and Claude model']
    assert [(option.label, option.value) for option in menu.options] == CHOICES
    assert [option.value for option in menu.options if option.default] == [stored]
