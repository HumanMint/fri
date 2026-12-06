"""The evidence pack builder (I-12): sections, missing-section README, keyed comparison, scrub, determinism."""

import json
import subprocess

import pytest

from fri.evals import baselines, evidence

GIT = ['git', '-c', 'user.name=Tess', '-c', 'user.email=tess@example.invalid', '-c', 'commit.gpgsign=false']
RESPONDER = {'provider': 'claude', 'model': 'demo-model', 'effort': 'high'}


def sh(cwd, *args):
    return subprocess.run([*GIT, *args], cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()


def repo(path, name):
    path.mkdir()
    sh(path, 'init', '-q')
    (path / 'a.txt').write_text('one\n')
    sh(path, 'add', '.')
    sh(path, 'commit', '-qm', f'start {name}')
    base = sh(path, 'rev-parse', 'HEAD')
    (path / 'b.txt').write_text('two\n')
    sh(path, 'add', '.')
    sh(path, 'commit', '-qm', f'add b to {name}')
    return base, sh(path, 'rev-parse', 'HEAD')


@pytest.fixture
def world(tmp_path):
    fri_base, fri = repo(tmp_path / 'fri-clone', 'fri')
    gene_base, gene = repo(tmp_path / 'gene-clone', 'gene')
    args = ['--bundle', 'demo-1', '--fri', fri, '--gene', gene, '--fri-base', fri_base, '--gene-base', gene_base,
            '--fri-repo', str(tmp_path / 'fri-clone'), '--gene-repo', str(tmp_path / 'gene-clone')]
    return tmp_path, args, fri


def record(responder=RESPONDER, fri_sha='f' * 40, at='2026-12-05T10:00:00+00:00', run='1', model='demo-model',
           outcomes=(('a', 'pass', 120), ('b', 'fail', 480))):
    value = {'suite': 'demo', 'evaluator': 'e' * 64, 'fixtures': 'd' * 64, 'responder': responder, 'grader': None}
    cases = {n: {'outcome': o, 'elapsed_ms': ms, 'provider': 'claude', 'model': model, 'tokens': 100,
                 'cost_micros': 2000} for n, o, ms in outcomes}
    return {'record': 1, 'key': value, 'key_id': baselines.key_id(value), 'run_id': run * 32, 'at': at,
            'fri_sha': fri_sha, 'cases': cases}


def inputs(root, fri):
    (root / 'records').mkdir()
    (root / 'records' / 'run.jsonl').write_text(
        '\n'.join(json.dumps(record(fri_sha=fri, run=r, at=f'2026-12-05T10:0{n}:00+00:00')) for r, n in zip('ab', '12')) + '\n')
    (root / 'transcripts').mkdir()
    (root / 'transcripts' / 'scene.jsonl').write_text(
        json.dumps({'transcript': 1, 'scenario': 'demo'}) + '\n' + json.dumps({'step': 1, 'in': 'hi'}) + '\n')
    (root / 'reviews').mkdir()
    (root / 'reviews' / 'r1.md').write_text('# Review\nReviewer: Reviewer One, demo model\n\nfindings\n\nCLEAN\n')
    (root / 'pytest.txt').write_text('collected\n12 passed, 1 skipped in 3.20s\n')
    (root / 'limits.md').write_text('The library waits after the last check; today the same gap exists.\n')
    return ['--records', str(root / 'records'), '--transcripts', str(root / 'transcripts'),
            '--findings', str(root / 'reviews'), '--checks', str(root / 'pytest.txt'),
            '--limits', str(root / 'limits.md')]


def build(root, args, out='pack', extra=()):
    return evidence.main([*args, '--out', str(root / out), *extra])


def test_full_pack_has_every_section(world):
    root, args, fri = world
    assert build(root, args, extra=inputs(root, fri)) == 0
    pack = root / 'pack'
    names = {str(p.relative_to(pack)) for p in pack.rglob('*') if p.is_file()}
    assert names == {'bundle.json', 'diff.md', 'checks.json', 'evals/demo.json', 'transcripts/scene.jsonl',
                     'spend.json', 'latency.json', 'findings.md', 'README.md'}
    assert 'add b to fri' in (pack / 'diff.md').read_text() and 'b.txt' in (pack / 'diff.md').read_text()
    assert json.loads((pack / 'checks.json').read_text())['local'][0]['result'] == 'passed'
    assert json.loads((pack / 'spend.json').read_text())['total'] == {'cases': 4, 'tokens': 400, 'cost_micros': 8000}
    assert json.loads((pack / 'latency.json').read_text())['demo'] == {'cases': 4, 'p50_ms': 120, 'p95_ms': 480}
    assert 'Reviewer One' in (pack / 'findings.md').read_text() and 'CLEAN' in (pack / 'findings.md').read_text()
    section = json.loads((pack / 'evals/demo.json').read_text())['keys'][0]
    assert section['responder'] == RESPONDER and section['runs'][0]['on_this_bundle'] and section['compare'] is None
    readme = (pack / 'README.md').read_text()
    assert '**missing**' not in readme and 'no --history' in readme
    assert 'checks.json`: present' in readme and 'same gap exists' in readme


def test_no_records_no_transcripts_are_named_missing(world):
    root, args, _ = world
    assert build(root, args) == 0
    pack = root / 'pack'
    assert sorted(p.name for p in pack.iterdir()) == ['README.md', 'bundle.json', 'diff.md']
    readme = (pack / 'README.md').read_text()
    for section in ('checks.json', 'evals/', 'transcripts/', 'spend.json', 'latency.json', 'findings.md',
                    'Known limits'):
        assert f'`{section}`: **missing**' in readme or f'- `{section}`: **missing**' in readme, section


def test_different_responder_has_no_baseline_naming_the_field(world):
    root, args, fri = world
    history = root / 'history'
    baselines.append(history, record(responder={**RESPONDER, 'provider': 'chatgpt', 'model': 'old-model'}))
    inputs(root, fri)
    assert build(root, args, extra=['--records', str(root / 'records'), '--history', str(history)]) == 0
    verdict = json.loads((root / 'pack/evals/demo.json').read_text())['keys'][0]['compare']
    assert verdict['verdict'] == 'no-baseline'
    assert any('differs in: responder' in reason for reason in verdict['reasons'])


def test_same_key_history_is_compared(world):
    root, args, fri = world
    baselines.append(root / 'history', record(run='c', at='2026-12-01T00:00:00+00:00'))
    inputs(root, fri)
    build(root, args, extra=['--records', str(root / 'records'), '--history', str(root / 'history')])
    assert json.loads((root / 'pack/evals/demo.json').read_text())['keys'][0]['compare']['verdict'] == 'ok'


# Each forbidden string is built at run time so this file holds none.
FORBIDDEN = {
    'absolute path': '/'.join(['', 'Users', 'tess', 'notes.txt']),
    'absolute path (home)': '/'.join(['', 'home', 'tess']),
    'absolute path (windows)': 'C:' + '\\' + 'Work',
    'snowflake-sized number': '1' * 15 + '2' * 3,
    'proxy_token': '_'.join(['proxy', 'token']),
    'credential (sk)': '-'.join(['sk', 'abcdefghijkl']),
    'credential (bearer)': ' '.join(['Bearer', 'abcdef']),
    'credential (field)': '"api_' + 'key": "' + 'a1' * 12 + '"',
    'host name': '.'.join(['box', 'ts', 'net']),
    'deny-file term': 'Zebra' + 'Cake',
}


@pytest.mark.parametrize('rule', FORBIDDEN)
def test_scrub_refuses_each_class_and_writes_nothing(world, capsys, rule):
    root, args, fri = world
    extra = inputs(root, fri)
    (root / 'transcripts' / 'scene.jsonl').write_text(
        json.dumps({'transcript': 1, 'scenario': 'demo', 'note': 'x ' + FORBIDDEN[rule] + ' y'}) + '\n')
    (root / 'deny.txt').write_text('zebracake\n')
    assert build(root, args, extra=[*extra, '--deny-file', str(root / 'deny.txt')]) == 1
    error = capsys.readouterr().err
    assert 'transcripts/scene.jsonl:1: ' + rule.split(' (')[0] in error
    assert FORBIDDEN[rule] not in error.replace(': ' + rule.split(' (')[0], '')  # the rule is named, not the text
    assert not (root / 'pack').exists() and not [p for p in root.iterdir() if p.name.startswith('.pack-')]


def test_digests_and_shas_are_not_snowflakes_but_long_digit_runs_are():
    evidence.scrub('x', '1' * 15 + 'a' * 25 + ' ' + '2' * 15 + 'b')  # a 40-character SHA and a 16-character key id
    for text in ('1' * 40, '1' * 20 + 'abc'):  # an all-digit "digest" is a number, and 23 is no digest length
        with pytest.raises(evidence.PackError, match='snowflake'):
            evidence.scrub('x', text)


def test_invalid_transcript_line_is_refused(world, capsys):
    root, args, fri = world
    extra = inputs(root, fri)
    (root / 'transcripts' / 'scene.jsonl').write_text('{"ok": 1}\nnot json\n')
    assert build(root, args, extra=extra) == 1
    assert 'scene.jsonl:2' in capsys.readouterr().err and not (root / 'pack').exists()


def test_out_inside_a_git_work_tree_is_refused(world, capsys):
    root, args, _ = world
    assert evidence.main([*args, '--out', str(root / 'fri-clone' / 'evidence' / 'pack')]) == 1
    assert 'inside a git work tree' in capsys.readouterr().err
    assert not (root / 'fri-clone' / 'evidence').exists()


def test_out_must_be_empty(world, capsys):
    root, args, _ = world
    (root / 'pack').mkdir()
    (root / 'pack' / 'old.txt').write_text('x')
    assert build(root, args) == 1 and 'not empty' in capsys.readouterr().err


def test_ci_reads_check_runs_with_gh_api_only(world, monkeypatch):
    root, args, fri = world
    real, calls = subprocess.run, []

    def fake(argv, *a, **kw):
        if argv[0] != 'gh':
            return real(argv, *a, **kw)
        calls.append(argv)
        runs = [{'name': 'tests', 'status': 'completed', 'conclusion': 'success', 'url': 'https://example.invalid/1'}]
        return subprocess.CompletedProcess(argv, 0, '\n'.join(json.dumps(r) for r in runs), '')

    monkeypatch.setattr(evidence.subprocess, 'run', fake)
    assert build(root, args, extra=['--ci']) == 0
    assert len(calls) == 2 and all(c[:2] == ['gh', 'api'] for c in calls)
    assert not {'-X', '--method', '-f', '-F', '--field', '--raw-field', '--input'} & {x for c in calls for x in c}
    ci = json.loads((root / 'pack/checks.json').read_text())['ci']
    assert ci['fri']['sha'] == fri and ci['fri']['runs'][0]['conclusion'] == 'success'


def test_gh_failure_writes_nothing(world, monkeypatch, capsys):
    root, args, _ = world
    real = subprocess.run
    monkeypatch.setattr(evidence.subprocess, 'run', lambda argv, *a, **kw: subprocess.CompletedProcess(
        argv, 1, '', 'boom') if argv[0] == 'gh' else real(argv, *a, **kw))
    assert build(root, args, extra=['--ci']) == 1 and 'gh api' in capsys.readouterr().err
    assert not (root / 'pack').exists()


def test_two_builds_match_except_built_at(world):
    root, args, fri = world
    extra = inputs(root, fri)
    assert build(root, args, 'one', extra) == 0 and build(root, args, 'two', extra) == 0
    files = sorted(p.relative_to(root / 'one') for p in (root / 'one').rglob('*') if p.is_file())
    assert len(files) == 9
    for name in files:
        if str(name) != 'bundle.json':
            assert (root / 'one' / name).read_bytes() == (root / 'two' / name).read_bytes(), name
    assert json.loads((root / 'one/bundle.json').read_text()).keys() == {'bundle', 'built_at', 'fri', 'gene'}


def test_a_sha_that_is_not_in_the_clone_is_refused(world, capsys):
    root, args, _ = world
    args[args.index('--gene') + 1] = 'a' * 40
    assert build(root, args) == 1 and not (root / 'pack').exists()
