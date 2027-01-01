"""The owner's chat model panel: Discord's row limits and the menus' names, on the real view."""

import asyncio
from collections import Counter
from types import SimpleNamespace

import discord
import pytest

from fri.fri_panel import ChatModelsView, model_name

CHOICES = [('Automatic', 'automatic'), ('Claude Opus 5.6', 'claude-opus-5-6'), ('Claude Sonnet 5.6', 'claude-sonnet-5-6'),
           ('Claude Opus 5.5', 'claude-opus-5-5'), ('Claude Sonnet 5.5', 'claude-sonnet-5-5')]


def panel(models=1, page=0, provider='claude', claude='', backup=False):
    names = [f'gpt-synthetic-{number}' for number in range(models)]
    state = {'models': names, 'selected': names[0], 'effort': 'high', 'settings_version': 1,
             'model_provider': provider, 'claude_chat_model': claude}

    async def build():  # A view needs a running loop.
        return ChatModelsView(SimpleNamespace(), 20, state, page, backup)
    return asyncio.run(build())


@pytest.mark.parametrize('models,page,buttons', [(1, 0, []), (60, 0, ['Next']), (60, 1, ['Previous', 'Next']),
                                                 (60, 2, ['Previous'])])
@pytest.mark.parametrize('provider,backup', [('chatgpt', False), ('claude', True)])
def test_every_row_fits_and_the_pages_can_be_turned(models, page, buttons, provider, backup):
    view, widths = panel(models, page, provider, backup=backup), Counter()
    for item in view.children:
        widths[item.row] += 5 if isinstance(item, discord.ui.Select) else 1
    assert max(widths.values()) <= 5 and set(widths) <= set(range(5))
    assert [item.label for item in view.children if getattr(item, 'label', None) in ('Previous', 'Next')] == buttons


@pytest.mark.parametrize('provider', ['claude', 'chatgpt'])
@pytest.mark.parametrize('claude,stored', [('', 'Automatic'), ('claude-opus-5-6', 'Claude Opus 5.6'), ('claude-sonnet-5-5', 'Claude Sonnet 5.5')])
def test_the_claude_menu_offers_each_model_and_names_the_stored_one_closed_too(provider, claude, stored):
    """Claude's models are the Model menu while Claude answers, and the backup's while OpenAI does."""
    name, view = ('Model', panel(claude=claude)) if provider == 'claude' else ('Claude model', panel(
        provider=provider, claude=claude, backup=True))
    [menu] = [item for item in view.children if (getattr(item, 'placeholder', None) or '').startswith(name + ':')]
    assert menu.placeholder == f'{name}: {stored}' and [(option.label, option.value) for option in menu.options] == CHOICES
    assert [option.label for option in menu.options if 'set now' in (option.description or '')] == [stored]


@pytest.mark.parametrize('model,name', [('claude-opus-5-6', 'Claude Opus 5.6'), ('gpt-6.3-astra', 'GPT-6.3 Astra'), ('gpt-6-luna', 'GPT-6 Luna')])
def test_models_are_named_as_people_say_them(model, name):
    assert model_name(model) == name
