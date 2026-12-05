"""Held-out eval suites (I-8 `skill-<intent>`, I-12): shape, canaries, digest and offline run. No model call."""

import json
import shutil
from collections import Counter

from test_eval_baselines import good_reply, run_main, verdict_of

from fri import fri_eval
from fri.evals import baselines as b
from integration.replay.sinks import CANARY, canary_token

HELD_OUT = b.fixture_file('x').parent / 'held_out'
RECAP = HELD_OUT / 'skill-recap'


def canary_problems(root):
    """Every file under a held-out folder holds exactly one canary, and no canary is shared between files."""
    seen, problems = Counter(), []
    for path in sorted(p for p in root.rglob('*') if p.is_file()):
        found = CANARY.findall(path.read_text())
        problems += [f'{path.name}: {len(found)} canaries'] * (len(found) != 1)
        seen.update(found)
    return problems + [f'{c} repeated' for c, n in seen.items() if n > 1]


def test_every_held_out_file_has_exactly_one_canary():
    assert any(HELD_OUT.rglob('*.json')) and canary_problems(HELD_OUT) == []
    for path in RECAP.glob('*.json'):  # The canary is the deterministic token for this suite and file.
        assert json.loads(path.read_text())['canary'] == canary_token('skill-recap', path.stem)


def test_the_canary_check_fails_without_or_with_extra_canaries(tmp_path):
    root = tmp_path / 'skill-x'
    shutil.copytree(RECAP, root)
    first = sorted(root.glob('*.json'))[0]
    text = first.read_text()
    first.write_text(text.replace(canary_token('skill-recap', first.stem), 'none'))
    assert canary_problems(root) == [f'{first.name}: 0 canaries']
    first.write_text(text + canary_token('other', 'x'))
    assert canary_problems(root) == [f'{first.name}: 2 canaries']
    first.write_text(text)
    (root / 'note.txt').write_text('no canary here')  # Any file type counts.
    assert canary_problems(root) == ['note.txt: 0 canaries']


def test_the_canary_is_not_in_the_text_the_model_sees():
    token = CANARY.search(next(RECAP.glob('*.json')).read_text()).group()
    assert all(token not in json.dumps({k: v for k, v in case.items() if k != 'expect'})
               for case in b.fixtures('skill-recap'))


def test_recap_cases_cover_the_brief():
    cases = b.fixtures('skill-recap')
    names = [c['name'] for c in cases]
    assert 12 <= len(cases) <= 16 and len(set(names)) == len(names)
    assert all(c['message'] and c['text'] == c['message'] and c['expect'] for c in cases)
    assert sum(n.startswith('near_') for n in names) >= 3
    existing = {c['text'] for c in fri_eval.catch_up_cases()}
    assert not existing & {c['text'] for c in cases} and not {c['name'] for c in fri_eval.catch_up_cases()} & set(names)
    assert any(c.get('source', {}).get('guild_id', 1) is None for c in cases)  # A DM case.
    assert any('blocked' in (c.get('action_result') or {}) for c in cases)  # A channel it cannot read.


def test_digest_covers_every_byte_of_the_folder(tmp_path, monkeypatch):
    root = tmp_path / 'fixtures'
    shutil.copytree(RECAP, root / 'held_out' / 'skill-recap')
    monkeypatch.setattr(b, 'fixture_file', lambda suite: root / (suite + '.json'))
    before = b.fixtures_digest('skill-recap')
    assert before == b.fixtures_digest('skill-recap') != b.canonical_digest(b.fixtures('skill-recap'))
    target = root / 'held_out' / 'skill-recap' / 'access.json'
    original = target.read_bytes()
    seen = {before}
    for change in (original + b'\n', original.replace(b'"canary"', b'"canary" ', 1), original[:-1]):
        target.write_bytes(change)
        seen.add(b.fixtures_digest('skill-recap'))
    target.write_bytes(original)
    (target.parent / 'extra.json').write_text('{}')
    seen.add(b.fixtures_digest('skill-recap'))
    assert len(seen) == 5 and b.key('skill-recap', {}, None)['fixtures'] == b.fixtures_digest('skill-recap')


def test_release_suite_keys_are_unchanged():
    assert b.fixtures_digest('controls') == b.canonical_digest(b.fixtures('controls'))
    assert b.held_out_files('controls') == []


def test_the_suite_runs_offline_and_loads_every_case(monkeypatch, tmp_path, capsys):
    sources, record = [], tmp_path / 'run.json'

    async def respond(text, context):
        sources.append((text, context['source']))
        return await good_reply(text, context)
    analyzer = verdict_of('pass')
    _, exit_text = run_main(monkeypatch, tmp_path, respond, suite='skill-recap', analyzer=analyzer, record=str(record))
    rows = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    cases = b.fixtures('skill-recap')
    # A canned "sure." fails the deterministic action checks; the point here is that every case loads and runs.
    assert [r['case'] for r in rows if ':grade' not in r['case']] == [c['name'] for c in cases]
    assert len(analyzer.calls) == len(cases) and 'Evaluation failed' in exit_text
    assert [t for t, _ in sources] == [c['message'] for c in cases]
    assert sum(s['guild_id'] is None for _, s in sources) == 1 and sources[0][1]['guild_id'] == '444'
    assert json.loads(record.read_text())['key']['fixtures'] == b.fixtures_digest('skill-recap')
