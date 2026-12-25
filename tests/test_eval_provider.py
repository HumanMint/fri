"""fri_eval's provider choice and per-case timing, offline."""

import json
from types import SimpleNamespace

import pytest
from test_eval_baselines import run_main

from fri import fri_eval
from fri.fri_chat import ChatResult


def test_claude_stays_an_alias_of_provider_claude():
    assert fri_eval.arguments(['--claude']).provider == 'claude'
    assert fri_eval.arguments(['--provider', 'chatgpt', '--suite', 'sass']).provider == 'chatgpt'
    assert fri_eval.arguments([]).provider is None


def test_the_claude_model_flag_refuses_an_unknown_model(capsys):
    with pytest.raises(SystemExit):
        fri_eval.arguments(['--provider', 'claude', '--claude-model', 'claude-opus-9-9'])
    assert "invalid choice: 'claude-opus-9-9'" in capsys.readouterr().err


@pytest.mark.parametrize('status,flag,expected', [
    ({'provider': 'claude', 'claude_chat_model': 'claude-sonnet-5-5'}, None, 'claude'),
    ({'provider': 'claude', 'claude_chat_model': ''}, 'chatgpt', 'chatgpt')])
@pytest.mark.parametrize('acknowledged', [False, True])
def test_each_line_names_its_provider_and_time(monkeypatch, tmp_path, capsys, status, flag, expected, acknowledged):
    async def respond(text, context):
        return ChatResult(status='completed', reply='sure.', provider='claude', elapsed_ms=1234, cost_micros=7,
                          model='claude-opus-5-5')
    chat = SimpleNamespace(force_provider=None, claude_chat_model='', respond=respond)
    _, _, posted = run_main(monkeypatch, tmp_path, None, 'pronouns', status, chat=chat, stored=acknowledged, provider=flag)
    rows = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert rows and all(row['provider'] == 'claude' and row['elapsed_ms'] == 1234 for row in rows)
    assert chat.force_provider == expected and chat.claude_chat_model == status.get('claude_chat_model', '')
    assert len(posted) == len(rows)
    assert all((report['provider'], report['cost_micros'], report['role']) == ('claude', 7, 'evaluation')
               for report in posted)
    usage = tmp_path / 'usage'
    assert not list(usage.glob('*.json'))
    queued = {path.stem for path in (usage / 'provider').glob('*.json')}
    assert queued == (set() if acknowledged else {report['attempt_id'] for report in posted})


@pytest.mark.parametrize('flag', [None, 'claude'])
def test_claude_without_a_key_stops_before_any_case_and_names_the_way_out(monkeypatch, tmp_path, capsys, flag):
    # Never a silent fall back to the plan: its scores would be recorded as Claude's.
    _, stopped, _ = run_main(monkeypatch, tmp_path, suite='pronouns', status={'provider': 'claude'}, key=None, provider=flag)
    out = capsys.readouterr()
    assert out.out == '' and ('claude (--provider)' if flag else "claude (the controller's effective /status provider)") in out.err
    assert ('--provider chatgpt' in stopped) is (flag is None)
    # The exit text is unchanged: a controller answering claude has model_provider claude too.
    assert stopped == 'No Claude key file (FRI_ANTHROPIC_KEY_FILE)' + (
        '' if flag else " for the controller's model_provider; pass --provider chatgpt to evaluate the plan")


GUARDED = {'provider': 'chatgpt', 'model_provider': 'claude', 'claude_spend_guard': True}


def test_a_spend_guard_still_stops_a_flagged_claude_run(monkeypatch, tmp_path, capsys):
    _, stopped, _ = run_main(monkeypatch, tmp_path, suite='pronouns', status=GUARDED, provider='claude')
    assert stopped == 'Gene’s Claude spend guard is active'
    out = capsys.readouterr()
    assert out.out == '' and out.err == 'eval provider: claude (--provider)\n'
