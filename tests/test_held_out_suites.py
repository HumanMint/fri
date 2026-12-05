"""Held-out eval suites (I-8 `skill-<intent>`, I-12): shape, canaries, digest and offline run. No model call."""

import asyncio
import json
import shutil
from collections import Counter
from datetime import datetime
from types import SimpleNamespace

import httpx
import pytest
from test_claude_fallback import REPLY, completed
from test_eval_baselines import PLAN, controller_for, good_reply, run_main, verdict_of

from fri import fri_chat, fri_eval
from fri.evals import baselines as b
from integration.replay.sinks import CANARY, canary_token

HELD_OUT = b.fixture_file('x').parent / 'held_out'
RECAP = HELD_OUT / 'skill-recap'


def request(case):
    """The member's words without the bot address, as D's trigger matcher reads them."""
    return case['text'].casefold().removeprefix('fri ').strip()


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
    existing = {request(c) for c in fri_eval.catch_up_cases()}
    assert not existing & {request(c) for c in cases} and not {c['name'] for c in fri_eval.catch_up_cases()} & set(names)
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
    assert len(seen) == 5
    (target.parent / 'extra.json').unlink()
    assert b.key('skill-recap', {}, None)['fixtures'] == before


def test_release_suite_fixture_digests_are_unchanged():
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


# --- round 1 corrections (fri #457) ----------------------------------------------------------------------

@pytest.fixture
def folder(monkeypatch, tmp_path):
    """A copy of the held-out folder the loader reads instead of the real one."""
    root = tmp_path / 'fixtures'
    suite = root / 'held_out' / 'skill-recap'
    shutil.copytree(RECAP, suite)
    monkeypatch.setattr(b, 'fixture_file', lambda name: root / (name + '.json'))
    return suite


def rewrite(path, edit):
    data = json.loads(path.read_text())
    edit(data)
    path.write_text(json.dumps(data))
    return data


def test_the_loader_rejects_a_token_outside_the_canary_field(folder):
    other = canary_token('skill-recap', 'near-miss')
    first = folder / 'windows.json'
    token = json.loads(first.read_text())['canary']
    nested = folder / 'nested' / 'near-miss.json'
    nested.parent.mkdir()
    shutil.move(folder / 'near-miss.json', nested)
    rewrite(nested, lambda d: d['cases'][0].update(expect=d['cases'][0]['expect'] + ' ' + other))
    with pytest.raises(ValueError, match='near-miss.json'):  # A nested file is read, so it is checked.
        b.fixtures('skill-recap')
    shutil.rmtree(nested.parent)
    shutil.copy(RECAP / 'near-miss.json', folder / 'near-miss.json')
    for edit in (lambda d: d['cases'][0].update(name=token),  # In a value.
                 lambda d: d['cases'][0].update({token: 1}),  # In a key.
                 lambda d: d['cases'][0].update(message=d['cases'][0]['message'] + ' ' + token)):
        original = first.read_text()
        rewrite(first, edit)
        with pytest.raises(ValueError, match='windows.json'):
            b.fixtures('skill-recap')
        first.write_text(original)


def test_the_loader_rejects_an_escaped_token_a_raw_count_misses(folder):
    target = folder / 'access.json'
    token = canary_token('skill-recap', 'access')
    original = target.read_text()
    name = json.loads(original)['cases'][0]['name']
    target.write_text(original.replace(name, r'\u0063' + token[1:], 1))  # Decodes to the token.
    assert len(CANARY.findall(target.read_text())) == 1  # A raw count still sees one.
    with pytest.raises(ValueError, match='access.json'):
        b.fixtures('skill-recap')
    with pytest.raises(ValueError):
        b.key('skill-recap', PLAN, PLAN)


@pytest.mark.parametrize('edit', [lambda d: d.pop('canary'), lambda d: d.update(canary='canary-xyz'),
                                  lambda d: d.update(canary=d['canary'] + ' x')])
def test_the_loader_requires_one_canary_token_field(folder, edit):
    rewrite(folder / 'access.json', edit)
    with pytest.raises(ValueError, match='access.json'):
        b.fixtures('skill-recap')


def test_the_loader_rejects_a_shared_canary_and_a_non_json_file(folder):
    token = json.loads((folder / 'windows.json').read_text())['canary']
    rewrite(folder / 'access.json', lambda d: d.update(canary=token))
    with pytest.raises(ValueError, match='shared'):
        b.fixtures('skill-recap')
    shutil.copy(RECAP / 'access.json', folder / 'access.json')
    (folder / 'note.txt').write_text('stray')
    with pytest.raises(ValueError):
        b.fixtures('skill-recap')


def test_the_loader_and_the_replay_sink_agree_on_the_canary_shape():
    assert b.CANARY.pattern == CANARY.pattern


def fake_run(monkeypatch, tmp_path, reply=lambda data: REPLY):
    """The whole suite through fake provider and controller transports; returns each request body and the record."""
    bodies, controller = [], controller_for({'provider': 'chatgpt'})

    def route(request):
        if request.url.host == 'fictional-controller.test':
            return controller(request)
        assert request.url.host == 'api.openai.com' and request.url.path == '/v1/responses'
        bodies.append(request.content)
        body = json.loads(request.content)
        judge = body['text']['format']['name'] == 'fri_internal'
        result = {'verdict': 'pass', 'reason': 'synthetic'} if judge else reply(json.loads(body['input'][-1]['content']))
        return httpx.Response(200, text=completed(result))
    client, transport = httpx.AsyncClient, httpx.MockTransport(route)
    monkeypatch.setattr(fri_eval.httpx, 'AsyncClient', lambda **kw: client(**(kw | {'transport': transport})))
    monkeypatch.setattr(fri_eval, 'Subscription', lambda _: SimpleNamespace(access_token=lambda: 'fake'))
    monkeypatch.setattr(fri_eval, 'claude_key', lambda: pytest.fail('unexpected key lookup'))
    monkeypatch.setattr(fri_chat, 'claude_key', lambda: pytest.fail('unexpected key lookup'))
    monkeypatch.setenv('GENE_CONTROLLER_URL', 'http://fictional-controller.test')
    monkeypatch.setenv('GENE_FRI_TOKEN', 'fake')
    monkeypatch.setenv('FRI_DATA', str(tmp_path))
    path = tmp_path / 'run.json'
    try:
        asyncio.run(fri_eval.main('skill-recap', record=str(path)))
    except SystemExit as stopped:
        assert str(stopped).startswith('Evaluation failed: '), stopped
    return bodies, path.read_text()


def test_no_canary_reaches_a_responder_payload_a_grader_payload_or_the_record(monkeypatch, tmp_path):
    bodies, record = fake_run(monkeypatch, tmp_path)
    tokens = [json.loads(p.read_text())['canary'] for p in RECAP.glob('*.json')]
    names = [json.loads(body)['text']['format']['name'] for body in bodies]
    assert len(tokens) == 4 and names.count('fri_internal') == 16 and len(names) > 16  # Replies and grades.
    assert all(t.encode() not in body for t in tokens for body in bodies)
    assert not any(t in record for t in tokens)


def test_the_digest_keeps_file_boundaries(tmp_path, monkeypatch):
    root = tmp_path / 'held_out' / 'skill-recap'
    root.mkdir(parents=True)
    monkeypatch.setattr(b, 'fixture_file', lambda name: tmp_path / (name + '.json'))
    first, second = root / 'a.bin', root / 'z.bin'
    first.write_bytes(b'first')
    second.write_bytes(b'last')
    before = b.fixtures_digest('skill-recap')
    first.write_bytes(b'first\0z.bin\0last')  # Two files' framing, as one file's bytes.
    second.unlink()
    assert b.fixtures_digest('skill-recap') != before


@pytest.mark.parametrize('name', ['near_find_one_post', 'near_what_did_kev_say'])
def test_lookup_cases_grade_only_what_they_can_show(name):
    case = next(c for c in b.fixtures('skill-recap') if c['name'] == name)
    assert case['expected_action'] == 'read_recent' and case['expected_arguments']['window'] == ['recent', '', None]
    assert 'no answer' in case['expect'].casefold() and 'not back' in case['expect'].casefold()
    assert 'action_result' not in case  # The grader has no rows, so the rubric asks for none.


def test_catch_up_rows_predate_their_request():
    impossible = []
    for case in b.fixtures('skill-recap'):
        evidence = case.get('action_result', {})
        if evidence.get('window') != 'since_my_last_message':
            continue
        requested = datetime.fromisoformat((case.get('source') or fri_eval.source())['at'])
        if any(datetime.fromisoformat(row['at']) >= requested for row in evidence['messages']):
            impossible.append(case['name'])
    assert impossible == []


def test_catch_up_scan_counts_its_stop_message():
    impossible = [case['name'] for case in b.fixtures('skill-recap')
                  if (e := case.get('action_result', {})).get('stopped_at') == 'your_last_message'
                  and e['scanned'] <= len(e['messages'])]
    assert impossible == []


@pytest.mark.parametrize('name', ['recap_named_channel_choice', 'recap_thread_choice'])
def test_a_channel_choice_names_its_window_and_rejects_a_pin_read(monkeypatch, tmp_path, name):
    case = next(c for c in b.fixtures('skill-recap') if c['name'] == name)
    channel, = case['expected_arguments']['channel_id']
    assert case['expected_arguments']['window'] == ['since_my_last_message'] and 'catch-up' in case['expect']

    def pins(data):
        action = {'kind': 'read_recent', 'channel_id': channel, 'window': 'pins'}
        return {**REPLY, 'reply': '', 'action': action} if data['message'] == case['message'] else REPLY
    _, record = fake_run(monkeypatch, tmp_path, reply=pins)
    assert json.loads(record)['cases'][name]['outcome'] == 'fail'


def test_the_loader_rejects_a_repeated_key(folder):
    """A repeated key would let JSON decoding drop a second, escaped token before the check sees it (r2 B1)."""
    path = folder / 'access.json'
    raw = path.read_text()
    escaped = r'c' + json.loads(raw)['canary'][1:]
    path.write_text(raw.replace('"cases": [', f'"shadow": "{escaped}", "shadow": null, "cases": [', 1))
    with pytest.raises(ValueError, match='access.json'):
        b.fixtures('skill-recap')


def test_the_loader_checks_the_text_after_the_responders_cleaning(folder):
    """clean() drops NULs, so a token split by one would be rebuilt in the request (r2 B2)."""
    path = folder / 'access.json'
    token = json.loads(path.read_text())['canary']
    rewrite(path, lambda d: d['cases'][0].update(message=d['cases'][0]['message'] + ' ' + token[:3] + '\0' + token[3:]))
    with pytest.raises(ValueError, match='access.json'):
        b.fixtures('skill-recap')


def test_a_size_limit_stop_is_reachable():
    """The reader stops at size_limit only when the next row would pass CATCH_UP_CHARS (r2 S3)."""
    from fri.fri_actions import CATCH_UP_CHARS, CATCH_UP_MESSAGES
    # The largest row the reader can build: surrogate-pair characters at its clean() limits.
    biggest = {'user_id': 2**64 - 1, 'name': '😀' * 60, 'at': '2026-10-19T16:40+00:00', 'text': '😀' * 300,
               'attachments': ['spoiler image'] * 10, 'pinned': True}
    cases = b.fixtures('skill-recap')
    for case in cases:
        e = case.get('action_result', {})
        if e.get('stopped_at') == 'size_limit':
            assert sum(len(json.dumps(row)) for row in [*e['messages'], biggest]) > CATCH_UP_CHARS, case['name']
        if e.get('stopped_at') == 'message_limit':
            assert e['scanned'] >= CATCH_UP_MESSAGES, case['name']
    assert any(c.get('action_result', {}).get('stopped_at') == 'message_limit' for c in cases)


def test_an_empty_held_out_folder_hashes_as_an_empty_manifest(folder):
    """r2 NIT: removing every file is a change the digest shows, not an unknown suite."""
    before = b.fixtures_digest('skill-recap')
    for path in folder.iterdir():
        path.unlink()
    assert b.fixtures_digest('skill-recap') == b.canonical_digest([]) != before


def test_the_named_channel_choice_asks_for_a_window_the_read_can_show():
    """r2 S4: the catch-up window ends at the speaker's last post, so the request can't name a clock time."""
    case = next(c for c in b.fixtures('skill-recap') if c['name'] == 'recap_named_channel_choice')
    assert 'morning' not in case['message'] and 'last' in case['message']
