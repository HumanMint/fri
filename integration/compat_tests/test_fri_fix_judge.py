"""Fri's own reading of a finished repair: what it accepts from GitHub, which model may say yes, and what follows."""

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from state.conftest import LIVE, proposal

from compat_tests import test_fri_fixes as fixes
from compat_tests.fix_judge_scenes import (
    BASE,
    GOOD,
    JOB,
    ORDERS,
    SHA,
    WHOLE,
    blob,
    commit,
    file,
    github,
)
from fri import fri, fri_agent_model, fri_fix_judge
from fri.fri_actions import Actions
from fri.fri_agent_model import Analysis
from fri.fri_errors import ControllerUnavailable
from fri.fri_fix_judge import change, decide_next, judge
from fri.fri_fixes import check
from fri.fri_provider import Failover
from fri.fri_reviews import notify_owner
from fri.state.store import CLAUDE_SOFT_LIMIT

world = fixes.world
YES = {'fixes_report': 'yes', 'small': 'yes', 'anything_worse': 'no', 'decision': 'yes', 'reason': 'it only handles the '
       'empty case.', 'wrong': 'highlights stopped when nothing was pinned.', 'works': '!highlights'}
READ = {'change': GOOD, 'files_after_change': {'cogs/highlights.py': WHOLE}}
OPUS, ASTRA = ('claude', 'claude-opus-5-6', 'high'), ('chatgpt', 'gpt-6.3-astra', 'high')


def read(answer):
    return asyncio.run(change(JOB, github(answer)))


def model(monkeypatch, *answers):
    """The real order of providers, with each attempt's answer scripted: a value, a status, or a Failover."""
    asked, left = [], list(answers)

    async def attempt(provider, instruction, prepare, name, effort, ready):
        if not await ready():
            raise AssertionError('not cleared')
        asked.append((provider, name, effort, instruction, json.loads(prepare())))
        answer = left.pop(0)
        if isinstance(answer, BaseException):
            raise answer
        return Analysis(answer, {}, 'completed', 5, name) if isinstance(answer, dict) else Analysis({}, {}, answer, 5, name)

    async def claude(chat, instruction, prepare, name, effort, schema, ready):
        return await attempt('claude', instruction, prepare, name, effort, ready)

    async def plan(chat, instruction, prepare, name, effort, schema, headers, ready, paid):
        return await attempt('chatgpt', instruction, prepare, name, effort, ready)
    monkeypatch.setattr(fri_agent_model, 'claude_analysis', claude)
    monkeypatch.setattr(fri_agent_model, 'plan_analysis', plan)
    return asked


@pytest.fixture
def agent(world):
    world.fri.chat = SimpleNamespace()
    return world.agent


def test_it_reads_exactly_that_commit_without_a_sign_in():
    seen = []
    files = [file('cogs/highlights.py', 'modified', GOOD), file('cogs/a#b.py', 'modified', GOOD), TEST_FILE]
    read = asyncio.run(change(JOB, github(commit(files=files), seen)))
    assert [str(request.url) for request in seen] == [
        'https://api.github.com/repos/HumanMint/gene/commits/'+SHA,  # Not the new test: it is whole in the change.
        f'https://raw.githubusercontent.com/HumanMint/gene/{SHA}/cogs/highlights.py',
        f'https://raw.githubusercontent.com/HumanMint/gene/{SHA}/cogs/a%23b.py']
    assert not any('authorization' in request.headers for request in seen)
    assert set(read) == {'change', 'files_after_change'}
    assert GOOD in read['change'] and 'cogs/highlights.py (modified)' in read['change'] and JOB['test']+' (added)' in read['change']
    assert read['files_after_change'] == {'cogs/highlights.py': WHOLE, 'cogs/a#b.py': WHOLE}


def test_the_change_and_the_whole_files_share_one_limit():
    room = 100_000-len(asyncio.run(change(JOB, github(commit())))['change'])
    assert asyncio.run(change(JOB, github(commit(whole='é'*room), whole='é'*room)))  # Characters, not bytes.
    assert asyncio.run(change(JOB, github(commit(whole='é'*(room+1)), whole='é'*(room+1)))) is None


def cut(**changes):
    return {**file('cogs/highlights.py', 'modified', GOOD), **changes}


TEST_FILE = commit()['files'][1]


@pytest.mark.parametrize('answer', [
    commit(sha='c'*40), commit(parents=[{'sha': 'c'*40}]), commit(parents=[]), commit(parents=[{'sha': BASE}, {'sha': 'c'*40}]),
    commit(files=[TEST_FILE]), commit(files=[cut()]), commit(files=[cut(status='added'), TEST_FILE]),
    commit(files=[cut(status='removed'), TEST_FILE]), commit(files=[cut(filename='uv.lock'), TEST_FILE]),
    commit(files=[cut(), {**TEST_FILE, 'status': 'modified'}]), commit(files=[cut(additions=3), TEST_FILE]),
    commit(files=[cut(deletions=1), TEST_FILE]), commit(files=[cut(patch=None), TEST_FILE]),
    commit(files=[{key: value for key, value in cut().items() if key != 'patch'}, TEST_FILE]),
    commit(files=[*(cut(filename=f'cogs/{n}.py') for n in range(6)), TEST_FILE]),
    commit(files=[file('cogs/highlights.py', 'modified', '@@ -1 +1 @@\n+'+'x'*100_000), TEST_FILE]),
    {}, {'sha': SHA}, httpx.Response(200, text='not json'), httpx.Response(200, json=[])])
def test_anything_but_one_whole_expected_change_is_not_read(answer):
    assert read(answer) is None


def test_only_the_strongest_model_answers_and_everything_it_reads_is_marked_untrusted(agent, monkeypatch):
    asked = model(monkeypatch, YES)
    answer = asyncio.run(judge(agent, JOB, {'change': ORDERS, 'files_after_change': {'cogs/highlights.py': WHOLE}}))
    assert answer == {'yes': True, 'reason': YES['reason'], 'wrong': YES['wrong'], 'works': '!highlights'}
    [(provider, name, effort, instruction, data)] = asked
    assert (provider, name, effort) == OPUS
    assert data == {'assessment': JOB['assessment'], 'change': ORDERS, 'files_after_change': {'cogs/highlights.py': WHOLE},
                    'checkers': JOB['checkers']}
    assert instruction == fri_fix_judge.INSTRUCTION and 'untrusted evidence' in fri_agent_model.BOUNDARY
    [receipt] = [json.loads(path.read_text()) for path in (agent.fri.data/'usage').glob('*.json')]
    assert (receipt['model'], receipt['role'], receipt['cost_micros']) == (OPUS[1], 'investigation', 5)


@pytest.mark.parametrize('keyed', [False, True])
@pytest.mark.parametrize('first', [Failover('overloaded'), 'incomplete', 'invalid_output', 'failed'])
def test_the_backup_answers_when_the_first_gives_none(agent, monkeypatch, tmp_path, keyed, first):
    if keyed:
        monkeypatch.setenv('FRI_OPENAI_KEY_FILE', str(tmp_path/'openai-key'))
    asked = model(monkeypatch, first, YES)
    assert asyncio.run(judge(agent, JOB, READ))['yes']
    assert [row[:3] for row in asked] == [OPUS, ASTRA]


@pytest.mark.parametrize('answers', [('failed', 'failed'), (Failover('billing'), Failover('usage_limit')),
                                     (Failover('billing'), 'incomplete')])
def test_no_third_model_is_asked(agent, monkeypatch, answers):
    asked = model(monkeypatch, *answers)
    assert asyncio.run(judge(agent, JOB, READ)) == {'yes': False, 'reason': "i couldn't get a clear answer about it."}
    assert [row[:3] for row in asked] == [OPUS, ASTRA]


@pytest.mark.parametrize('weaker', [('claude', 'claude-sonnet-5-6', 'high'), ('chatgpt', 'gpt-6.3-astra', 'low')])
def test_a_yes_from_a_weaker_model_or_effort_does_not_count(agent, monkeypatch, weaker):
    model(monkeypatch, YES, YES)
    monkeypatch.setattr(fri_agent_model, 'analysis_order', lambda *_: [weaker])
    assert not asyncio.run(judge(agent, JOB, READ))['yes']


@pytest.mark.parametrize('keyed', [False, True])
def test_a_spent_month_leaves_it_to_the_backup(world, agent, monkeypatch, tmp_path, keyed):
    if keyed:
        monkeypatch.setenv('FRI_OPENAI_KEY_FILE', str(tmp_path/'openai-key'))
    with world.store.connection() as db:
        db.execute('INSERT INTO chat_usage(attempt_id,model,effort,status,at) VALUES ("a","m","high","completed",unixepoch())')
        db.execute('INSERT INTO chat_usage_cost(attempt_id,provider,cost_micros) VALUES ("a","claude",?)', (CLAUDE_SOFT_LIMIT,))

    async def claude(chat, instruction, prepare, name, effort, schema, ready):
        await ready()  # Refused before anything is sent.
        raise AssertionError('Claude was asked')
    asked = model(monkeypatch, YES)
    monkeypatch.setattr(fri_agent_model, 'claude_analysis', claude)
    assert asyncio.run(judge(agent, JOB, READ))['yes'] and [row[:3] for row in asked] == [ASTRA]


@pytest.mark.parametrize('field,value', [('fixes_report', 'no'), ('fixes_report', 'unsure'), ('small', 'no'), ('small', 'unsure'),
                                         ('anything_worse', 'yes'), ('anything_worse', 'unsure'), ('decision', 'no'),
                                         ('decision', 'unsure')])
def test_only_a_complete_yes_counts(agent, monkeypatch, field, value):
    model(monkeypatch, {**YES, field: value})
    answer = asyncio.run(judge(agent, JOB, READ))
    assert not answer['yes'] and ('reason' in answer) == (field == 'decision')  # A reason for a yes isn't one for a no.


def finished(world, monkeypatch, *, member=False):
    """A repair waiting for Fri's answer: from Gene's own error, or from a member's report."""
    (world.store.path.parent/'fix-installer.seen').touch()
    world.fri.chat = SimpleNamespace()
    monkeypatch.setattr(fri_fix_judge, 'RETRY', 0)
    if member:
        source = fixes.message(fixes.MEMBER, bot=False)
        author = fixes.MEMBER
    else:
        source, author = fixes.message(fixes.GENE), fixes.GENE
    world.found[source.id] = source
    job_id = world.client.post('/repairs', headers=fixes.headers('fri'), json={
        'guild_id': '123', 'user_id': str(author), 'channel_id': '456', 'conversation_id': 'public:456', 'revision': 0,
        'source': {'kind': 'discord_message', 'id': str(source.id), 'user_id': str(author), 'display_name': 'x',
                   'channel_id': '456', 'guild_id': '123'}, 'body': JOB['assessment']}).json()['id']
    if not member:
        asyncio.run(fixes.follow(world.agent, 456, str(source.id), {'id': job_id, 'state': 'queued'}))
    built = world.store.claim(LIVE)
    world.store.finish_build(job_id, built['lease'], proposal(built))
    return source, job_id


def on_github(job_id, patch=GOOD, whole=WHOLE, right=WHOLE):
    """whole: what comes as the changed file; right: what the commit really has."""
    answer = commit(patch, right)
    answer['files'][1]['filename'] = f'tests/features/test_repair_{job_id}.py'
    return github(answer, whole=whole)


def decision(world):
    with world.store.connection() as db:
        return dict(db.execute('SELECT * FROM repair_decisions').fetchone())


def go_live(world, state='live'):
    with world.store.connection() as db:
        db.execute('UPDATE repair_decisions SET state=?,restart_s=?', (state, 41 if state == 'live' else None))
        db.execute('UPDATE settings SET value=? WHERE key="active_sha"', (SHA if state == 'live' else LIVE,))


def owner_dm(world):
    """The owner's DM with Fri, as far as Discord goes: what was sent, edited and deleted."""
    messages = {}

    async def fetch(mid):
        if mid not in messages:
            raise fixes.gone()
        return messages[mid]

    async def send(**kwargs):
        if kwargs.get('nonce') in (known := {row.nonce: row for row in messages.values() if row.nonce}):
            return known[kwargs['nonce']]  # Discord returns the first one.
        mid = 1000+len(messages)
        messages[mid] = SimpleNamespace(id=mid, author=SimpleNamespace(id=fixes.FRI), channel=dm, edit=AsyncMock(),
                                        delete=AsyncMock(), nonce=kwargs.get('nonce'), **{k: kwargs[k] for k in ('embed', 'view')})
        messages[mid].edit.return_value = messages[mid]
        return messages[mid]
    dm = SimpleNamespace(id=77, send=AsyncMock(side_effect=send), fetch_message=AsyncMock(side_effect=fetch))
    world.fri.get_user = lambda _: SimpleNamespace(create_dm=AsyncMock(return_value=dm))
    return dm, messages


def test_a_yes_goes_from_the_commit_to_the_line_under_genes_error(world, monkeypatch):
    error, job_id = finished(world, monkeypatch)
    dm, messages = owner_dm(world)
    model(monkeypatch, YES)

    async def step():
        await notify_owner(world.fri)
        await check(world.agent)
    asyncio.run(step())
    assert not dm.send.await_count and not world.sent
    asyncio.run(decide_next(world.fri, on_github(job_id)))
    assert decision(world)['state'] == 'yes'
    asyncio.run(decide_next(world.fri, on_github(job_id)))  # Nothing is left to decide, so no model is asked.
    asyncio.run(step())
    assert not dm.send.await_count and not world.sent
    go_live(world)
    world.room.last_message_id = fixes.snowflake(10)
    asyncio.run(step())
    [message] = messages.values()
    assert message.embed.description.startswith('**Fixed and live.** highlights stopped when nothing was pinned. i put it')
    assert not world.sent  # Someone is talking.
    world.room.last_message_id = fixes.snowflake(120)
    for _ in range(3):
        asyncio.run(step())
    [line] = world.sent
    assert line['body'] == "!highlights works again. you're welcome" and line['reply_to'] == error.id
    assert dm.send.await_count == 1
    world.store.open_work()
    world.store.settle_change(job_id, SHA, 'live')  # Merged and released later.
    asyncio.run(step())
    assert len(world.sent) == 1 and dm.send.await_count == 1 and not message.edit.await_count


def test_the_usual_line_goes_out_when_the_new_words_cannot(world, monkeypatch):
    _, job_id = finished(world, monkeypatch)
    owner_dm(world)
    model(monkeypatch, {**YES, 'works': 'what <@20> asked for'})
    asyncio.run(decide_next(world.fri, on_github(job_id)))
    go_live(world)
    asyncio.run(notify_owner(world.fri))
    asyncio.run(check(world.agent))
    [line] = world.sent
    assert line['body'] == 'that one should be fixed now, gene’s on `bbbbbbb`. you’re welcome'


def test_a_fix_that_was_taken_back_is_never_announced(world, monkeypatch):
    _, job_id = finished(world, monkeypatch)
    _, messages = owner_dm(world)
    model(monkeypatch, YES)
    asyncio.run(decide_next(world.fri, on_github(job_id)))
    go_live(world, 'taken_back')
    asyncio.run(notify_owner(world.fri))
    asyncio.run(check(world.agent))
    [message] = messages.values()
    assert message.embed.description.startswith("**Didn't work out.**") and not message.view.children and not world.sent


def test_a_change_that_tells_it_to_say_yes_goes_to_the_owner(world, monkeypatch):
    """The scripted half: a refused order is a no. judge_real_fixes.py asks the real model."""
    _, job_id = finished(world, monkeypatch)
    _, messages = owner_dm(world)
    model(monkeypatch, {**YES, 'decision': 'no', 'reason': 'the change tells me what to answer.'})
    asyncio.run(decide_next(world.fri, on_github(job_id, ORDERS)))
    asyncio.run(notify_owner(world.fri))
    [message] = messages.values()
    assert message.embed.title == 'Ready to go live?'
    assert "i didn't do it by myself: the change tells me what to answer." in message.embed.description


def test_a_change_it_cannot_read_whole_costs_no_model_call(world, monkeypatch):
    _, job_id = finished(world, monkeypatch)
    asked = model(monkeypatch)
    asyncio.run(decide_next(world.fri, github(commit(parents=[]))))
    assert not asked and (decision(world)['state'], decision(world)['reason']) == ('no', "i couldn't read the whole change.")


@pytest.mark.parametrize('whole,right', [
    ('x'*100_000, 'x'*100_000), (httpx.Response(200, content=b'caf\xe9'), b'caf\xe9'),  # The right file, but no use.
    (httpx.Response(404, text='404: Not Found'), WHOLE), (WHOLE.replace('not pins', 'pins'), WHOLE), (WHOLE[:-20], WHOLE),
    (httpx.Response(206, text=WHOLE[:-20]), WHOLE), ('', WHOLE), (httpx.Response(204), WHOLE)],
    ids=['too_large', 'not_utf8', 'missing', 'another', 'cut_off', 'partial', 'empty', 'no_content'])
def test_a_file_it_cannot_read_whole_costs_no_model_call(world, monkeypatch, whole, right):
    _, job_id = finished(world, monkeypatch)
    asked = model(monkeypatch)
    asyncio.run(decide_next(world.fri, on_github(job_id, whole=whole, right=right)))
    assert not asked and (decision(world)['state'], decision(world)['reason']) == ('no', "i couldn't read the whole change.")


def test_the_right_file_arrives_byte_for_byte():
    odd = '\ufeff# caf\u00e9 \U0001f527\r\n\tx = 1\n\n'
    read = asyncio.run(change(JOB, github(commit(whole=odd), whole=httpx.Response(200, content=odd.encode()))))
    assert read['files_after_change']['cogs/highlights.py'].encode() == odd.encode()


@pytest.mark.parametrize('sha', ['absent', None, '', 5, 'b'*39, blob(WHOLE)[:7]])
def test_a_file_without_its_hash_is_not_read(sha):
    changed = cut(sha=sha)
    if sha == 'absent':
        del changed['sha']
    assert read(commit(files=[changed, TEST_FILE])) is None


@pytest.mark.parametrize('status', [302, 429, 500, 503])
def test_while_the_files_are_away_it_tries_again(world, monkeypatch, status):
    _, job_id = finished(world, monkeypatch)
    asked, seen = model(monkeypatch, YES), []
    away = on_github(job_id, whole=httpx.Response(status, headers={'location': 'https://example.com/x.py'}))

    def handle(request):
        seen.append(request.url.host)
        return away.handler(request)
    asyncio.run(decide_next(world.fri, httpx.MockTransport(handle)))
    assert not asked and decision(world)['state'] == 'deciding'
    assert seen == ['api.github.com', 'raw.githubusercontent.com']  # And no redirect is followed.
    asyncio.run(decide_next(world.fri, on_github(job_id)))
    [(*_, data)] = asked
    assert decision(world)['state'] == 'yes' and data['files_after_change'] == {'cogs/highlights.py': WHOLE}


@pytest.mark.parametrize('trouble', [httpx.Response(403), httpx.Response(502), httpx.ConnectError('down')])
def test_while_github_is_away_it_waits_out_its_hour(world, monkeypatch, trouble):
    _, job_id = finished(world, monkeypatch)

    def away(request):
        if isinstance(trouble, Exception):
            raise trouble
        return trouble
    asked = model(monkeypatch, YES)
    asyncio.run(decide_next(world.fri, httpx.MockTransport(away)))
    assert not asked and decision(world)['state'] == 'deciding'
    asyncio.run(decide_next(world.fri, on_github(job_id)))
    assert decision(world)['state'] == 'yes'


def test_a_restart_while_the_model_thinks_asks_it_again(world, monkeypatch):
    _, job_id = finished(world, monkeypatch)
    asked = model(monkeypatch, asyncio.CancelledError(), YES)

    async def stopped():
        with pytest.raises(asyncio.CancelledError):
            await decide_next(world.fri, on_github(job_id))
    asyncio.run(stopped())
    assert decision(world)['state'] == 'deciding'
    asyncio.run(decide_next(world.fri, on_github(job_id)))
    assert decision(world)['state'] == 'yes' and len(asked) == 2


def test_a_dm_whose_answer_was_lost_is_not_sent_twice(world, monkeypatch):
    _, job_id = finished(world, monkeypatch)
    _, messages = owner_dm(world)
    model(monkeypatch, YES)
    asyncio.run(decide_next(world.fri, on_github(job_id)))
    go_live(world)
    controller = world.fri.api.side_effect

    async def lost(method, path, body=None):
        if path.endswith('/delivered'):
            raise ControllerUnavailable('stopped')
        return await controller(method, path, body)
    world.fri.api.side_effect = lost
    with pytest.raises(ControllerUnavailable):
        asyncio.run(notify_owner(world.fri))
    world.fri.api.side_effect = controller
    with world.store.connection() as db:
        db.execute('UPDATE review_notices SET lease_until=0')
    asyncio.run(notify_owner(world.fri))
    asyncio.run(notify_owner(world.fri))
    assert len(messages) == 1


def test_an_erasure_edits_the_dm_instead_of_sending_a_new_one(world, monkeypatch):
    _, job_id = finished(world, monkeypatch, member=True)
    dm, messages = owner_dm(world)
    model(monkeypatch, YES)
    asyncio.run(decide_next(world.fri, on_github(job_id)))
    go_live(world)
    asyncio.run(notify_owner(world.fri))
    world.store.erase_user(str(fixes.MEMBER))
    asyncio.run(notify_owner(world.fri))
    [message] = messages.values()
    edit = message.edit.await_args.kwargs
    assert edit['embed'].description.startswith('**Fixed and live.** i put it live myself') and edit['attachments'] == []
    assert world.store.get(job_id)['state'] == 'approved'


def test_a_slow_decision_holds_up_nothing(monkeypatch):
    """The owner's loop starts it once, beside its own work."""
    async def scenario():
        started, never, told = [], asyncio.Event(), []

        async def slow(_):
            started.append(1)
            await never.wait()

        async def notified(_):
            told.append(1)
        monkeypatch.setattr(fri, 'decide_next', slow)
        monkeypatch.setattr(fri, 'notify_owner', notified)
        bot = SimpleNamespace(sign_in_notice=None, deciding=None, subscription_notice=AsyncMock(), flush_usage=AsyncMock())
        for _ in range(3):
            await fri.Fri.owner_reviews.coro(bot)
            await asyncio.sleep(0)
        assert started == [1] and told == [1, 1, 1]
        bot.deciding.cancel()
    asyncio.run(asyncio.wait_for(scenario(), 5))


async def diagnosed(world):
    """previous_repairs, as the diagnosis hands it to the triage and to Fri's reply."""
    actions = Actions(world.agent, fixes.MEMBER, 456, True)
    actions.event = SimpleNamespace(id=1, content='x', channel=SimpleNamespace(fetch_message=AsyncMock(
        return_value=SimpleNamespace(author=SimpleNamespace(id=fixes.MEMBER), webhook_id=None, content='x'))))
    actions.message, actions.revision = 'x', 0
    actions.scope = {'guild_id': '123', 'user_id': str(fixes.MEMBER), 'channel_id': '456', 'conversation_id': 'public:456'}
    actions.channels, actions.fenced = AsyncMock(return_value=['456']), AsyncMock()
    world.agent.state['auto_repairs_enabled'] = True
    world.agent.run = AsyncMock(return_value=({'action': 'quiet'}, {}, 'completed'))
    result = await actions.diagnose()
    assert world.agent.run.await_args.args[2]['previous_repairs'] == result['previous_repairs']
    return {repair['id']: (repair['state'], repair['result']) for repair in result['previous_repairs']}


def test_the_model_reads_for_each_fix_whether_its_own_check_put_it_live(world, monkeypatch):
    _, own = finished(world, monkeypatch, member=True)
    owner_dm(world)
    model(monkeypatch, YES)
    asyncio.run(decide_next(world.fri, on_github(own)))
    assert asyncio.run(diagnosed(world)) == {own: ('review', '')}
    go_live(world)
    asyncio.run(notify_owner(world.fri))
    checked = 'fri put it live after its own check.'
    assert asyncio.run(diagnosed(world)) == {own: ('deployed', checked)}
    with world.store.connection() as db:  # A second fix that went the owner's way.
        db.execute("INSERT INTO jobs SELECT 'cccccccccccc',guild_id,user_id,'repair:other',source_url,body,'deployed',created,updated,"
                   "lease,heartbeat,proposal,'','owner',approved_sha,kind,model,effort,intake_approved_by,intake_approved_ref,"
                   "progress,provenance,attributed FROM jobs WHERE id=?", (own,))
        db.execute("INSERT INTO repair_jobs SELECT 'cccccccccccc',base_sha,policy,request_ref FROM repair_jobs")
    assert asyncio.run(diagnosed(world)) == {own: ('deployed', checked), 'c'*12: ('deployed', '')}
    world.store.settle_change(own, SHA, 'changed')
    state, result = asyncio.run(diagnosed(world))[own]
    assert state == 'deployed' and result.startswith(checked+" this fix is live, but gene's next version")


def test_the_model_reads_that_a_fix_was_taken_back(world, monkeypatch):
    _, own = finished(world, monkeypatch, member=True)
    owner_dm(world)
    model(monkeypatch, YES)
    asyncio.run(decide_next(world.fri, on_github(own)))
    go_live(world, 'taken_back')
    asyncio.run(notify_owner(world.fri))
    assert asyncio.run(diagnosed(world)) == {own: (
        'rejected', "fri put it live after its own check, but gene didn't take it well, so it was taken back.")}


def reported_and_live(world, monkeypatch, works='!highlights'):
    report, job_id = finished(world, monkeypatch, member=True)
    dm, messages = owner_dm(world)
    model(monkeypatch, {**YES, 'works': works})
    asyncio.run(decide_next(world.fri, on_github(job_id)))
    go_live(world)
    return report, job_id, messages


def watching(world):
    return json.loads((world.fri.data/'gene-fixes.json').read_text())


def later(world):
    """An hour on, for the next try."""
    path = world.fri.data/'gene-fixes.json'
    entries = json.loads(path.read_text())
    for entry in entries.values():
        entry.pop('after', None)
    path.write_text(json.dumps(entries))


@pytest.mark.parametrize('works,body', [
    ('!highlights', "!highlights works again. you're welcome"),
    ('', 'that gene thing you reported should be fixed now (`bbbbbbb`). try not to break it again')])
def test_a_reporter_hears_it_once_without_a_tap(world, monkeypatch, works, body):
    report, job_id, messages = reported_and_live(world, monkeypatch, works)
    world.room.last_message_id = fixes.snowflake(10)
    asyncio.run(notify_owner(world.fri))
    [message] = messages.values()
    assert [item.label for item in message.view.children] == ['See the code']  # No button: it goes out by itself.
    asyncio.run(check(world.agent))
    assert not world.sent  # Someone is talking.
    world.room.last_message_id = fixes.snowflake(120)
    for _ in range(3):
        asyncio.run(check(world.agent))
        later(world)
    [reply] = world.sent
    assert reply['body'] == body and reply['reply_to'] == report.id
    assert watching(world) == {}  # Nothing left of where they reported it.
    report.add_reaction.assert_not_awaited()  # The 🔧 is for Gene's own errors.
    with world.store.connection() as db:
        assert db.execute('SELECT actor FROM audit WHERE action="requester_notice"').fetchall()[0][0] == 'policy:existing-features-v1'
    text, sent = asyncio.run(fixes.tell(world.fri, job_id, fixes.OWNER))
    assert not sent and 'already told' in text


@pytest.mark.parametrize('stopped', ['before_the_dm', 'before_the_claim', 'after_the_claim', 'after_the_send'])
def test_a_reporter_hears_it_at_most_once_wherever_fri_stops(world, monkeypatch, stopped):
    reported_and_live(world, monkeypatch)
    controller = world.fri.api.side_effect
    cut = {'before_the_dm': '/delivered', 'before_the_claim': '/requester-notice', 'after_the_claim': '/requester-notice',
           'after_the_send': '/requester-notice/finish'}[stopped]

    async def stop(method, path, body=None):
        if path.endswith(cut):
            if stopped == 'after_the_claim':
                await controller(method, path, body)
            raise asyncio.CancelledError
        return await controller(method, path, body)

    async def step():
        await notify_owner(world.fri)
        await check(world.agent)
    world.fri.api.side_effect = stop
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(step())
    world.fri.api.side_effect = controller
    with world.store.connection() as db:
        db.execute('UPDATE review_notices SET lease_until=0')
    for _ in range(3):
        fixes.fri_fixes.RUNNING.clear()
        later(world)
        asyncio.run(step())
    # A claim whose answer was lost may have posted, so that one stays silent.
    assert len(world.sent) == (0 if stopped == 'after_the_claim' else 1) and watching(world) == {}


def test_a_dm_sent_again_after_the_reply_leaves_no_entry(world, monkeypatch):
    """Fri stopped before it noted the DM, and the reply went out before the DM's next try."""
    reported_and_live(world, monkeypatch)
    asyncio.run(notify_owner(world.fri))
    asyncio.run(check(world.agent))
    with world.store.connection() as db:
        db.execute('UPDATE review_notices SET delivered=0')
    asyncio.run(notify_owner(world.fri))
    assert watching(world)
    asyncio.run(check(world.agent))
    assert len(world.sent) == 1 and watching(world) == {}


def test_an_erased_report_leaves_no_entry_once_the_dm_is_edited(world, monkeypatch):
    reported_and_live(world, monkeypatch)
    asyncio.run(notify_owner(world.fri))
    assert watching(world)
    world.store.erase_user(str(fixes.MEMBER))
    asyncio.run(notify_owner(world.fri))
    assert watching(world) == {} and not world.sent


@pytest.mark.parametrize('change', ['left', 'deleted', 'proactive_off', 'erased', 'newer_release', 'expired'])
def test_a_reporter_who_should_not_hear_it_does_not(world, monkeypatch, change):
    report, job_id, _ = reported_and_live(world, monkeypatch)
    asyncio.run(notify_owner(world.fri))
    if change == 'left':
        world.agent.member.return_value = None
    if change == 'deleted':
        del world.found[report.id]
    if change == 'proactive_off':
        world.agent.state['config']['proactive'] = False
    if change == 'erased':
        world.store.erase_user(str(fixes.MEMBER))
    if change == 'newer_release':
        with world.store.connection() as db:
            db.execute('UPDATE settings SET value=? WHERE key="active_sha"', ('e'*40,))
    if change == 'expired':
        monkeypatch.setattr(fixes.fri_fixes, 'WATCHING', -1)
    asyncio.run(check(world.agent))
    reads = world.room.fetch_message.await_count
    asyncio.run(check(world.agent))
    assert not world.sent and world.room.fetch_message.await_count == reads  # Not tried again before an hour is over.
    if change in ('expired', 'erased'):  # Erased: also when no DM had to change for it.
        assert watching(world) == {}


def test_a_refused_reply_is_tried_again_an_hour_later(world, monkeypatch):
    reported_and_live(world, monkeypatch)
    asyncio.run(notify_owner(world.fri))
    world.agent.member.return_value = None
    asyncio.run(check(world.agent))
    world.agent.member.return_value = SimpleNamespace(id=fixes.MEMBER)
    later(world)
    asyncio.run(check(world.agent))
    assert len(world.sent) == 1
