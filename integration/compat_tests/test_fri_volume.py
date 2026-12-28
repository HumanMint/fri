"""Gene's volume: Fri looks, answers and changes it in one turn, from 1 to 100.

Everything runs through the real admission path (Agent.handle) with the in-repo controller, a scripted reply model and
a stand-in Gene that polls and finishes each command.
"""
import asyncio
import json
import time

import pytest

from compat_tests.test_fri_bare_no import pending, world
from compat_tests.test_fri_times import delivered
from fri.fri_outcomes import one
from fri.fri_outcomes import receipt as tool_receipt
from fri.state.control_store import Controls
from fri.state.gene_controls import COMMANDS, quick_control

LOOK = {'action': {'kind': 'gene_command', 'action': 'now_playing', 'argument': ''}}


def volume(number):
    return {'action': {'kind': 'gene_command', 'action': 'volume', 'argument': number}}


def words(reply):
    return {'reply': reply}


async def gene(monkeypatch, tmp_path, *script, level=60, playing='Paper Lanterns', older=False):
    """world() with a Gene at `level` that answers as Red does. The model says `script` in order, one step a request.
    w.ran is what Gene ran."""
    steps = list(script)
    w = await world(monkeypatch, tmp_path, lambda request: steps.pop(0))
    w.ran, w.steps, w.level = [], steps, level
    controls, asked = Controls(w.store), w.fri.api
    controls.poll(list(COMMANDS))

    def output(action, argument):
        if action == 'volume':
            w.level = int(argument)
            return f'Volume:\n{w.level}%'+('' if playing else '\nNothing playing.')
        if action not in ('now_playing', 'queue'):
            return 'Skipped'
        if not playing:
            return 'Nothing is playing and the queue is empty.'
        return f'Now playing: {playing}'+('' if older else f'\nVolume: {w.level} (server maximum: 150)')

    async def api(method, path, body=None):
        result = await asked(method, path, body)
        while path == '/controls' and (claim := controls.poll(list(COMMANDS))):
            w.ran.append((claim['action'], claim['argument']))
            controls.finish(claim['id'], claim['lease'], {'output': output(claim['action'], claim['argument'])})
        return result
    w.fri.api = api
    return w


async def tell(w, text):
    """The member's message, a while after any earlier command of theirs, and what Fri said to it."""
    with w.store.connection() as db:
        db.execute('UPDATE gene_controls SET created=created-10')  # Gene takes one message's commands every 3 seconds.
    event = w.message(text)
    texts = delivered(event)
    await w.agent.handle(event)
    await asyncio.gather(*w.agent.saved_turns.tasks)
    return texts


def run(monkeypatch, tmp_path, scenario, *script, **options):
    async def scene():
        w = await gene(monkeypatch, tmp_path, *script, **options)
        try:
            await scenario(w)
            assert w.steps == []  # The model was asked exactly as often as the script expects.
        finally:
            await w.fri.close()
    asyncio.run(scene())


def heard(w):
    """Everything the model's newest request says, as text."""
    return json.dumps(w.sent[-1], ensure_ascii=False)


def test_louder_is_a_look_and_one_step_in_the_same_turn(monkeypatch, tmp_path):
    async def scenario(w):
        assert await tell(w, 'fri louder') == ['up to 80']
        assert w.ran == [('now_playing', ''), ('volume', '80')]
        assert 'Volume: 60 (server maximum: 150)' in json.dumps(w.sent[1])
    run(monkeypatch, tmp_path, scenario, LOOK, volume('80'), words('up to 80'))


@pytest.mark.parametrize('level,playing,seen', [(100, 'Paper Lanterns', 'Volume: 100 (server maximum: 150)'),
                                                (60, None, 'Nothing is playing and the queue is empty.')],
                         ids=['at-the-top', 'nothing-playing'])
def test_louder_with_nowhere_to_go_is_only_a_look(monkeypatch, tmp_path, level, playing, seen):
    async def scenario(w):
        assert await tell(w, 'fri louder') == ['no can do']
        assert w.ran == [('now_playing', '')] and seen in heard(w)
    run(monkeypatch, tmp_path, scenario, LOOK, words('no can do'), level=level, playing=playing)


@pytest.mark.parametrize('older', [False, True], ids=['this Gene', 'an older Gene'])
def test_how_loud_is_a_look_and_an_answer(monkeypatch, tmp_path, older):
    async def scenario(w):
        assert await tell(w, 'fri how loud is it') == ['loud enough']
        assert w.ran == [('now_playing', '')] and 'Now playing: Paper Lanterns' in heard(w)
        assert ('Volume: 60 (server maximum: 150)' in heard(w)) is not older
    run(monkeypatch, tmp_path, scenario, LOOK, words('loud enough'), older=older)


@pytest.mark.parametrize('later', [False, True], ids=['right after', 'later'])
def test_the_words_fri_gives_for_a_number_set_it_without_the_model(monkeypatch, tmp_path, later):
    said = "it's at 60. say fri volume 100 for the max"

    async def scenario(w):
        assert await tell(w, 'fri is that as loud as it goes') == [said]
        assert w.ran == [('now_playing', '')] and pending(w) is None and len(w.sent) == 2
        assert w.agent.active[1, 20] > time.time()  # Listening to them without its name.
        if later:
            w.agent.active[1, 20] = time.time()-1
            assert await tell(w, 'volume 100') == [] and w.ran == [('now_playing', '')]  # Now it isn't.
        assert await tell(w, 'fri volume 100') == ["volume's at 100% now."]
        assert w.ran[1:] == [('volume', '100')] and len(w.sent) == 2
    run(monkeypatch, tmp_path, scenario, LOOK, words(said))


def test_what_is_playing_shows_the_volume_without_the_model(monkeypatch, tmp_path):
    async def scenario(w):
        assert await tell(w, "fri what's playing") == ['gene returned:\nNow playing: Paper Lanterns\nVolume: 60 (server maximum: 150)']
        assert w.ran == [('now_playing', '')] and w.sent == []
    run(monkeypatch, tmp_path, scenario)


@pytest.mark.parametrize('number', ['0', '00', '000'])
def test_zero_goes_to_the_model_and_queues_nothing(monkeypatch, tmp_path, number):
    async def scenario(w):
        assert await tell(w, f'fri volume {number}') == ["can't mute. want me to pause it?"]
        assert w.ran == [] and quick_control(f'fri volume {number}') is None
        assert "Can't mute; offer pause." in heard(w)
    run(monkeypatch, tmp_path, scenario, words("can't mute. want me to pause it?"))


@pytest.mark.parametrize('number,playing,reply', [('1', 'Paper Lanterns', "volume's at 1% now."),
                                                  ('100', None, "volume's at 100% now. nothing playing.")])
def test_both_ends_of_the_range_work_without_the_model(monkeypatch, tmp_path, number, playing, reply):
    async def scenario(w):
        assert await tell(w, f'fri volume {number}') == [reply]
        assert w.ran == [('volume', number)] and w.sent == []
    run(monkeypatch, tmp_path, scenario, playing=playing)


def test_a_refused_volume_keeps_its_form():
    refused = tool_receipt('gene_command', {'action': 'volume', 'done': True, 'blocked': 'Gene denied access.'})
    assert one(refused) == 'that step was rejected: gene denied access.'
    other = tool_receipt('gene_command', {'action': 'volume', 'done': True,
                                          'output': 'Unable To Change Volume\nYou need the DJ role to change the volume.'})
    assert one(other).startswith('gene returned:\nUnable To Change Volume')
