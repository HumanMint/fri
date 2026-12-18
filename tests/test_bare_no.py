import pytest

from fri.state.fri_pending import cancelled


@pytest.mark.parametrize('text', ['no', 'nah', 'nope', 'No.', 'nope!', 'fri no', 'ok no', 'nah thanks', 'no please'])
def test_a_bare_no_cancels_by_default_but_can_answer_a_question(text):
    assert cancelled(text) and not cancelled(text, bare_no=False)


@pytest.mark.parametrize('text', ['stop', 'cancel', 'cancel that', 'never mind', 'nevermind', 'nvm', 'forget it',
                                  'leave it', 'hold on', 'not now', "don't play that", 'no, never mind', 'nah cancel',
                                  'no stop', 'fri stop please', 'Stop.'])
def test_an_explicit_cancellation_cancels_either_way(text):
    assert cancelled(text) and cancelled(text, bare_no=False)


@pytest.mark.parametrize('text', ['Hold On by Wilson Phillips', 'Nevermind by Nirvana', 'no diggity', 'stop making sense'])
def test_a_song_title_never_cancels(text):
    assert not cancelled(text) and not cancelled(text, bare_no=False)
