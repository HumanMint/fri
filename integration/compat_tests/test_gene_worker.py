"""Gene's real coding worker against this controller, from the report to live. The agents are scripted; Gene's own
tests cover what they may do. Needs the paired Gene checkout, so it runs in the red leg."""

import time
from importlib.util import find_spec
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from compat_tests.red import red
from fri.state.api import create_app
from fri.state.config import Settings
from fri.state.reviews import request_reference

KEYS = {'runtime': 'r' * 32, 'worker': 'w' * 32, 'deploy': 'd' * 32, 'fri': 'f' * 32}
MEMBER, OWNER = '111122223333444455', '222233334444555566'
CHANNEL = '333344445555666677'  # As long as a real one: a short number also turns up in random job ids and commits.
CODE = 'def score(up, own):\n    return up\n'
FIXED = 'def score(up, own):\n    return up - own\n'


def snowflake():
    return str(int(time.time() * 1000 - 1420070400000) << 22)


class World:
    """Both sides: Fri's app with a member's report or request in it, and Gene's worker on a small repository."""

    def __init__(self, folder, monkeypatch):
        tests = Path(find_spec('gene').origin).parents[2]/'tests'
        monkeypatch.syspath_prepend(str(tests))
        import worker_harness as harness
        from gene.client import ControllerClient
        self.harness = harness
        monkeypatch.setattr(harness, 'repository', self.repository)
        self.worker = harness.make_worker(folder, monkeypatch, '1-crash')
        self.app = create_app(Settings(folder/'gene.sqlite3', '123', OWNER, KEYS['runtime'], KEYS['worker'], KEYS['deploy'],
                                       workshop_channel_id=CHANNEL, fri_token=KEYS['fri']))
        self.store = self.app.state.store
        self.store.bootstrap(self.live)
        self.store.set_paused(False, OWNER)
        monkeypatch.setenv('GENE_WORKER_TOKEN', KEYS['worker'])
        monkeypatch.setenv('GENE_CONTROLLER_URL', 'http://127.0.0.1:9')  # Its default is where a live Fri listens.
        self.worker.api = ControllerClient('worker')
        self.worker.api.client = TestClient(self.app, headers={'Authorization': 'Bearer '+KEYS['worker']})
        self.stages = self.worker.docker.instead
        allow = {'decision': 'allow', 'reason': 'The existing rule says so in its own text.'}
        self.stages['verify'] = self.answers(allow)
        self.stages['review'] = self.answers({**allow, 'personal': False})
        self.stages['reproduce'] = self.writes('tests/features/test_repair_{id}.py', 'from cogs.scoring import score\n\n\n'
                                               'def test_own_votes_do_not_count():\n    assert score(3, 1) == 2\n', allow)
        self.stages['code'] = self.writes('cogs/scoring.py', FIXED)

    def repository(self, folder, plant=None, extra=None):
        source = folder/'source'
        for name, text in {'cogs/scoring.py': CODE, 'tests/features/test_scoring.py': 'from cogs.scoring import score\n\n\n'
                           'def test_votes():\n    assert score(3, 0) == 3\n', 'uv.lock': '', 'ops/Dockerfile': ''}.items():
            (source/name).parent.mkdir(parents=True, exist_ok=True)
            (source/name).write_text(text)
        git = self.harness.git
        for step in (['init', '-q'], ['add', '-A'], ['commit', '-q', '-m', 'Gene']):
            git(source, *step)
        git(folder, 'clone', '-q', '--bare', str(source), 'gene.git')
        self.live = git(source, 'rev-parse', 'HEAD')
        return folder/'gene.git', self.live

    def answers(self, result):
        return lambda root, prompt: ([self.harness.answered(structured_output=result)], 0)

    def writes(self, path, text, result=None):
        def act(root, prompt):
            (root/path.format(id=self.job)).write_text(text)
            return [self.harness.answered(structured_output=result)], 0
        return act

    def fri(self, path, body):
        response = TestClient(self.app).post(path, headers={'Authorization': 'Bearer '+KEYS['fri']}, json=body)
        assert response.status_code == 200, response.text
        return response.json()

    def report(self):
        answer = self.fri('/repairs', {
            'guild_id': '123', 'user_id': MEMBER, 'channel_id': CHANNEL, 'conversation_id': 'public:'+CHANNEL, 'revision': 0,
            'body': 'Assessment: own votes count.\n\nProposed repair: leave them out.',
            'source': {'kind': 'discord_message', 'id': snowflake(), 'user_id': MEMBER, 'display_name': 'A Member',
                       'channel_id': CHANNEL, 'guild_id': '123'}})
        assert answer['accepted'], answer
        self.job = answer['id']

    def ask(self):
        self.job = self.fri('/requests', {
            'guild_id': '123', 'user_id': MEMBER, 'channel_id': CHANNEL, 'source_id': 'message', 'body': 'Leave own votes out.',
            'source_url': f'https://discord.com/channels/123/{CHANNEL}/789'})['id']

    def answer(self, phase, decision='approve'):
        job = self.store.get(self.job)
        reference = request_reference(job) if phase == 'intake' else job['proposal']['sha']
        self.fri(f'/requests/{self.job}/review', {'guild_id': '123', 'user_id': OWNER, 'phase': phase,
                                                 'reference': reference, 'decision': decision})

    @property
    def state(self):
        return self.store.get(self.job)['state']

    @property
    def pull(self):
        [pull] = self.worker.github.pulls.values()
        return pull


@pytest.fixture
def world(tmp_path, monkeypatch):
    return World(tmp_path, monkeypatch)


@red
def test_a_reported_fault_is_fixed_shown_to_the_owner_and_live_after_their_yes(world):
    world.report()
    world.worker.tick()
    assert world.state == 'review', world.store.get(world.job)['result']
    for _ in range(2):  # However often it looks, only the owner's yes moves it.
        world.worker.tick()
    assert world.state == 'review' and 'codex_verdict: pending' in world.pull['body'] and world.pull['state'] == 'open'
    seen = '\n'.join([*world.worker.docker.prompts, world.pull['title'], world.pull['body']])
    assert 'own votes count' in seen and not any(text in seen for text in (MEMBER, 'A Member', 'discord.com', CHANNEL))
    assert world.store.usage()[0]['attempts'] == 4 and world.store.status()['claude_spend_guard'] is False
    world.answer('release')
    world.worker.tick()
    sha = world.store.get(world.job)['approved_sha']
    assert 'codex_verdict: no-blocking @ '+sha in world.pull['body'] and sha == world.pull['head']['sha']
    world.pull.update(merged=True, state='closed')
    world.worker.tick()
    assert world.state == 'approved'  # Merged, but no release holds it yet.
    world.worker.github.live = True
    world.worker.tick()
    assert world.state == 'deployed' and world.store.open_work()['jobs'] == []


@red
def test_a_feature_is_handed_out_only_after_the_owners_tap_and_a_no_closes_it(world):
    world.ask()
    world.worker.tick()
    assert world.state == 'awaiting_owner' and not world.worker.docker.calls  # Nobody tapped, so nothing was built.
    world.answer('intake')
    world.worker.tick()
    assert world.state == 'review' and world.worker.docker.stages()[0] == 'code'
    world.answer('release', 'reject')
    world.worker.tick()
    assert world.pull['state'] == 'closed' and world.state == 'rejected' and world.store.open_work()['jobs'] == []


@red
def test_a_used_up_plan_puts_the_job_back_with_what_it_has_spent(world):
    world.report()
    verify = world.stages['verify']
    world.stages['verify'] = lambda root, prompt: ([world.harness.answered(
        0.5, is_error=True, subtype='error_during_execution', api_error='rate_limit')], 1)
    world.worker.tick()
    assert world.state == 'queued' and not world.worker.github.pulls
    world.stages['verify'] = verify
    world.worker.clock.now += 1800
    world.worker.tick()
    assert world.state == 'review' and world.store.usage()[0]['cost_micros'] == 250_000+500_000+4*250_000


@red
@pytest.mark.parametrize('decision,state,words', [
    ('feature', 'awaiting_owner', 'new feature, not a bug.'), ('works_as_designed', 'closed', 'not a bug:'),
    ('duplicate', 'closed', 'reported before:'), ('manual', 'needs_attention', 'It needs a maintainer.')])
def test_a_report_that_is_no_fault_ends_with_a_reason_and_no_code(world, decision, state, words):
    world.report()
    world.stages['verify'] = world.answers({'decision': decision, 'reason': 'It needs a maintainer.'})
    world.worker.tick()
    assert world.state == state and world.store.get(world.job)['result'].startswith(words)
    assert 'code' not in world.worker.docker.stages() and not world.worker.github.pulls


@red
@pytest.mark.parametrize('switch', ['off', 'release'])
def test_nothing_is_taken_while_coding_is_off_or_a_release_runs(world, switch):
    world.report()
    with world.store.connection() as db:
        db.execute('UPDATE settings SET value=? WHERE key=?', ('true', 'paused') if switch == 'off' else ('1.3.0', 'release_hold'))
    world.worker.tick()
    assert world.state == 'queued' and not world.worker.docker.calls


@red
def test_an_erased_report_takes_its_pull_request_with_it(world):
    world.report()
    world.worker.tick()
    world.store.erase_user(MEMBER)
    world.worker.tick()
    assert world.state == 'rejected' and world.pull['state'] == 'closed' and world.store.open_work()['jobs'] == []
