"""Closing the loop when Gene gets fixed, against the real controller: Fri's own line, the owner's Tell reporter."""

import asyncio
import datetime as dt
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import discord
import httpx
import pytest
from fastapi.testclient import TestClient
from state.conftest import LIVE, proposal
from state.conftest import ship as shipped

from compat_tests.shared_helpers import headers
from fri import fri_fixes
from fri.fri_agent import Agent
from fri.fri_errors import ControllerRejected
from fri.fri_fixes import TELL_ID, check, follow, offers_tell, tell
from fri.fri_reviews import review_message
from fri.state import runtime_state
from fri.state.api import create_app
from fri.state.config import Settings
from fri.state.fri_agent_store import DEFAULTS
from fri.state.reviews import owner_dm_component, request_reference
from fri.state.store import Store

GENE, FRI, OWNER, MEMBER = 88, 99, 10, 20


def snowflake(age=0):
    return discord.utils.time_snowflake(dt.datetime.now(dt.timezone.utc)-dt.timedelta(seconds=age))


def message(author, id=None, bot=True):
    return SimpleNamespace(id=id or snowflake(5), author=SimpleNamespace(id=author, bot=bot), webhook_id=None,
                           add_reaction=AsyncMock(), jump_url='https://discord.com/channels/123/456/1')


def gone():
    return discord.NotFound(SimpleNamespace(status=404, reason='Not Found'), 'Unknown Message')


def channel(found, last=None):
    def fetch(id):
        if id not in found:
            raise gone()
        return found[id]
    guild = SimpleNamespace(id=123, me=SimpleNamespace(id=FRI))
    deleted = []

    def partial(mid):
        async def delete():
            deleted.append(mid)
        return SimpleNamespace(id=mid, delete=AsyncMock(side_effect=delete))

    return SimpleNamespace(id=456, parent_id=None, guild=guild, last_message_id=last or snowflake(600),
                           permissions_for=lambda _: discord.Permissions.all(),
                           fetch_message=AsyncMock(side_effect=fetch),
                           get_partial_message=partial, deleted=deleted)


@pytest.fixture
def world(tmp_path, monkeypatch):
    settings = Settings(Path(tmp_path/'api.sqlite3'), '123', str(OWNER), 'runtime-'+'x'*32, 'worker-'+'x'*32,
                        'deploy-'+'x'*32, workshop_channel_id='456', agent_channels='456', fri_token='fri-'+'x'*32)
    client = TestClient(create_app(settings))
    store = Store(settings.db)
    store.bootstrap('a'*40)
    store.set_paused(False, 'owner')
    store.update_models([{'id': 'gpt-6-astra', 'name': 'GPT-6 Astra', 'efforts': ['high'], 'default_effort': 'high'}])
    store.select_model('gpt-6-astra', 'high', 'owner')

    async def api(method, path, body=None):
        response = client.request(method, path, json=body, headers=headers('fri'))
        if 400 <= response.status_code < 500:
            raise ControllerRejected(response.json().get('detail', ''), response.status_code)
        assert response.status_code < 500, response.text
        return response.json()

    found = {}
    room = channel(found)
    fri = SimpleNamespace(owner_id=OWNER, guild_id=123, workshop_id=456, user=SimpleNamespace(id=FRI),
                          data=tmp_path/'data',
                          api=AsyncMock(side_effect=api), get_channel=lambda id: room if id == 456 else None,
                          fetch_channel=AsyncMock(side_effect=lambda id: room))
    agent = Agent(fri)
    agent.state = {'config': {**DEFAULTS, 'enabled': True}, 'channels': ['456'], 'history_channels': []}
    agent.gene_id = GENE
    agent.member = AsyncMock(return_value=SimpleNamespace(id=MEMBER))
    fri.agent = agent
    sent = []

    async def send_once(_, post, *, reply_to=None, **__):
        sent.append({**post, 'reply_to': reply_to})
        return {'id': str(snowflake())}

    monkeypatch.setattr('fri.fri_workspace.send_once', send_once)
    return SimpleNamespace(store=store, client=client, fri=fri, agent=agent, room=room, found=found, sent=sent)


def ship(store, job_id, sha='b'*40):
    job = store.get(job_id)
    if job['state'] == 'awaiting_owner':
        store.review_decision(job_id, 'intake', request_reference(job), 'approve', 'owner')
    built = store.claim(LIVE)
    assert built['id'] == job_id
    store.finish_build(job_id, built['lease'], proposal(built, sha))
    assert shipped(store, job_id, sha)['state'] == 'deployed'


def unknown(store):
    rollback = store.rollback('123', 'owner')
    deploying = store.claim_deploy()
    assert deploying['id'] == rollback['id']
    store.finish_deploy(deploying['id'], deploying['lease'], False, 'Red did not come back.', runtime_unknown=True)
    assert store.status()['active_sha'] == 'b'*40 and store.status()['runtime_unknown']


def filed(world):
    error = message(GENE)
    world.found[error.id] = error
    world.agent.run = AsyncMock(return_value=({'summary': 'Evidence uncertain', 'proposed_request': 'Fix the stuck track'},
                                              {}, 'completed'))
    asyncio.run(world.agent.investigate(456, {'id': str(error.id), 'text': 'Track Stuck error'}))
    [job_id] = json.loads((world.fri.data/'gene-fixes.json').read_text())
    return error, job_id


def reported(world):
    report = message(MEMBER, bot=False)
    world.found[report.id] = report
    response = world.client.post('/repairs', headers=headers('fri'), json={
        'guild_id': '123', 'user_id': str(MEMBER), 'channel_id': '456', 'conversation_id': 'public:456', 'revision': 0,
        'source': {'kind': 'discord_message', 'id': str(report.id), 'user_id': str(MEMBER), 'display_name': 'Member',
                   'channel_id': '456', 'guild_id': '123'}, 'body': 'Assessment: the vote counter counts self votes.'})
    job_id = response.json()['id']
    ship(world.store, job_id)
    while True:
        notice = world.client.post('/reviews/claim', headers=headers('fri')).json()
        if notice['job']['id'] == job_id:
            assert notice['phase'] == 'status' and notice['job']['state'] == 'deployed'
            return report, job_id, notice
        world.client.post(f"/reviews/{notice['job']['id']}/delivered", headers=headers('fri'),
                          json={'lease': notice['lease'], 'channel_id': '1', 'message_id': '2'})


def test_a_filed_gene_error_gets_a_wrench_and_one_line_once_its_fix_ships(world):
    error, job_id = filed(world)
    error.add_reaction.assert_awaited_once_with('🔧')
    assert world.store.get(job_id)['source_id'] == f'gene-error:{error.id}'
    asyncio.run(check(world.agent))
    assert not world.sent and job_id in json.loads((world.fri.data/'gene-fixes.json').read_text())
    ship(world.store, job_id)
    asyncio.run(check(world.agent))
    [line] = world.sent
    assert line['reply_to'] == error.id and line['target_id'] == '456'
    assert line['body'] == 'that one should be fixed now, gene’s on `bbbbbbb`. you’re welcome'
    asyncio.run(check(world.agent))
    assert len(world.sent) == 1 and json.loads((world.fri.data/'gene-fixes.json').read_text())[job_id]['done']


def test_an_error_already_marked_gets_no_second_reaction(world):
    error, job_id = filed(world)  # Its saved `marked` is all a later start knows: which emoji went on isn't kept.
    assert json.loads((world.fri.data/'gene-fixes.json').read_text())[job_id]['marked']
    error.add_reaction.reset_mock()

    async def scenario():
        await check(world.agent)
        await follow(world.agent, 456, str(error.id), {'id': 'c'*12, 'state': 'queued'})
        await asyncio.gather(*fri_fixes.MARKING)

    asyncio.run(scenario())
    error.add_reaction.assert_not_awaited()


def test_a_busy_room_waits_for_a_lull(world):
    error, job_id = filed(world)
    ship(world.store, job_id)
    world.room.last_message_id = snowflake(10)
    asyncio.run(check(world.agent))
    assert not world.sent
    world.room.last_message_id = snowflake(120)
    asyncio.run(check(world.agent))
    assert len(world.sent) == 1


@pytest.mark.parametrize('ending', ['rejected', 'rolled_back', 'expired', 'deleted', 'proactive_off'])
def test_nothing_but_a_live_fix_is_announced(world, ending):
    error, job_id = filed(world)
    if ending == 'rejected':
        world.store.reject(job_id, 'owner')
    else:
        ship(world.store, job_id)
    if ending == 'rolled_back':
        world.store.rollback('123', 'owner')
        deploying = world.store.claim_deploy()
        world.store.finish_deploy(deploying['id'], deploying['lease'], True, 'Rolled back.')
    if ending == 'expired':
        path = world.fri.data/'gene-fixes.json'
        entries = json.loads(path.read_text())
        entries[job_id]['message_id'] = str(snowflake(3*86400+1))
        path.write_text(json.dumps(entries))
    if ending == 'deleted':
        del world.found[error.id]
    if ending == 'proactive_off':
        world.agent.state['config']['proactive'] = False
        world.fri.api.reset_mock()
    asyncio.run(check(world.agent))
    assert not world.sent
    remaining = json.loads((world.fri.data/'gene-fixes.json').read_text())
    assert (job_id in remaining) == (ending == 'proactive_off')


def test_no_fixed_line_while_genes_runtime_is_unknown_until_cleared(world):
    error, job_id = filed(world)
    ship(world.store, job_id)
    unknown(world.store)
    asyncio.run(check(world.agent))
    assert not world.sent
    with world.store.connection() as db:
        runtime_state.known(db)
    asyncio.run(check(world.agent))
    [line] = world.sent
    assert line['reply_to'] == error.id and line['body'] == fri_fixes.fixed_line('b'*40)


def test_a_line_discord_did_not_confirm_is_never_repeated(world, monkeypatch):
    error, job_id = filed(world)
    ship(world.store, job_id)
    attempts = []

    async def lost(*args, **kwargs):
        attempts.append(args)
        raise httpx.ReadTimeout('lost')

    monkeypatch.setattr('fri.fri_workspace.send_once', lost)
    asyncio.run(check(world.agent))
    asyncio.run(check(world.agent))
    assert len(attempts) == 1


def test_only_genes_own_error_gets_a_wrench_and_malformed_watch_is_dropped(world):
    impostor = message(MEMBER, bot=False)
    world.found[impostor.id] = impostor
    asyncio.run(follow(world.agent, 456, str(impostor.id), {'id': 'c'*12, 'state': 'queued'}))
    impostor.add_reaction.assert_not_awaited()
    path = world.fri.data/'gene-fixes.json'
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({'d'*12: {'channel_id': '456'}, 'not-a-job': {}}))
    asyncio.run(check(world.agent))
    assert json.loads(path.read_text()) == {}


def test_the_owner_tells_the_reporter_once(world):
    report, job_id, notice = reported(world)
    assert offers_tell(world.fri, notice)
    embed, attachment, view = review_message(notice, tell=True)
    attachment.close()
    [button] = view.children
    assert button.item.custom_id == f'fri:tell:{job_id}' and button.item.label == 'Tell reporter'
    text, sent = asyncio.run(tell(world.fri, job_id, OWNER))
    assert sent and text.startswith('told them: ')
    [reply] = world.sent
    assert reply['reply_to'] == report.id and reply['target_id'] == '456'
    assert reply['body'] == 'that gene thing you reported should be fixed now (`bbbbbbb`). try not to break it again'
    text, sent = asyncio.run(tell(world.fri, job_id, OWNER))
    assert not sent and 'already told' in text and len(world.sent) == 1
    with world.store.connection() as db:
        assert db.execute('SELECT state FROM requester_notices WHERE job_id=?', (job_id,)).fetchone()[0] == 'sent'


def test_a_member_hears_when_their_report_of_fri_itself_is_fixed(world):
    report, store = message(MEMBER, bot=False), world.store
    world.found[report.id] = report
    with store.connection() as db:
        db.execute("INSERT INTO settings VALUES ('fri_active_sha', ?)", ('e'*40,))
    job_id = world.client.post('/repairs', headers=headers('fri'), json={
        'guild_id': '123', 'user_id': str(MEMBER), 'channel_id': '456', 'conversation_id': 'public:456', 'revision': 0,
        'source': {'kind': 'discord_message', 'id': str(report.id), 'user_id': str(MEMBER), 'display_name': 'Member',
                   'channel_id': '456', 'guild_id': '123'}, 'bot': 'fri', 'body': 'Assessment: reminders lose an hour.'}).json()['id']
    job = store.claim('e'*40, 'fri')
    store.finish_build(job_id, job['lease'], proposal(job, base='e'*40, bot='fri'))
    store.approve(job_id, 'b'*40, 'owner')
    store.open_work()
    store.settle_change(job_id, 'b'*40, 'live')
    text, sent = asyncio.run(tell(world.fri, job_id, OWNER))
    assert sent and [line['body'] for line in world.sent] == ["that's fixed now. thanks for telling me."], text


@pytest.mark.parametrize('status,again', [(403, True), (500, False)])
def test_a_refused_reply_can_be_tapped_again_but_an_unconfirmed_one_cannot(world, monkeypatch, status, again):
    report, job_id, _ = reported(world)

    async def refused(*args, **kwargs):
        request = httpx.Request('POST', 'https://discord.com/api/v10/channels/456/messages')
        raise httpx.HTTPStatusError('refused', request=request, response=httpx.Response(status, request=request))

    monkeypatch.setattr('fri.fri_workspace.send_once', refused)
    text, sent = asyncio.run(tell(world.fri, job_id, OWNER))
    assert not sent
    assert ('tap again' in text) == again and ('not sending it twice' in text) != again
    with world.store.connection() as db:
        state = db.execute('SELECT state FROM requester_notices WHERE job_id=?', (job_id,)).fetchone()[0]
    assert state == ('failed' if again else 'uncertain')
    text, sent = asyncio.run(tell(world.fri, job_id, OWNER))
    assert ('may already' in text) != again


@pytest.mark.parametrize('change', ['deleted', 'edited_author', 'not_allowed', 'archived', 'bot_reporter', 'left'])
def test_nothing_posts_when_the_report_is_not_reachable_now(world, change):
    report, job_id, notice = reported(world)
    if change == 'deleted':
        del world.found[report.id]
    if change == 'edited_author':
        report.author = SimpleNamespace(id=MEMBER+1, bot=False)
    if change == 'not_allowed':
        world.agent.state['channels'] = []
        world.fri.workshop_id = 1
    if change == 'archived':
        world.room.archived = True
    if change == 'left':
        world.agent.member.return_value = None
    if change == 'bot_reporter':
        world.agent.gene_id = MEMBER
        assert not offers_tell(world.fri, notice)
    text, sent = asyncio.run(tell(world.fri, job_id, OWNER))
    assert not sent and text.startswith('didn’t send it') and not world.sent
    with world.store.connection() as db:
        assert db.execute('SELECT state FROM requester_notices WHERE job_id=?', (job_id,)).fetchone() is None


@pytest.mark.parametrize('change', ['turned_off', 'another_release'])
def test_nothing_posts_when_something_changes_while_the_claim_is_on_its_way(world, change):
    _, job_id, _ = reported(world)
    controller = world.fri.api.side_effect

    async def api(method, path, body=None):
        answer = await controller(method, path, body)
        if path.endswith('/requester-notice'):
            if change == 'turned_off':
                world.agent.state['config']['enabled'] = False
            else:
                answer['job']['approved_sha'] = 'c'*40
        return answer

    world.fri.api.side_effect = api
    text, sent = asyncio.run(tell(world.fri, job_id, OWNER))
    assert not sent and text.startswith('didn’t send it') and not world.sent
    with world.store.connection() as db:  # Nothing went out, so it can be tapped again.
        assert db.execute('SELECT state FROM requester_notices WHERE job_id=?', (job_id,)).fetchone()[0] == 'failed'


def test_tell_takes_back_reply_if_erased_mid_send_and_gates_component(world, monkeypatch):
    report, job_id, _ = reported(world)
    posted_id = snowflake()

    async def send_and_erase(_, post, *, reply_to=None, **__):
        world.sent.append({**post, 'reply_to': reply_to})
        world.store.erase_user(str(MEMBER))
        return {'id': str(posted_id)}

    monkeypatch.setattr('fri.fri_workspace.send_once', send_and_erase)
    text, sent = asyncio.run(tell(world.fri, job_id, OWNER))
    assert not sent and text.startswith('took the reply back:')
    assert world.room.deleted == [posted_id]
    owner_dm = SimpleNamespace(guild_id=None, user=SimpleNamespace(id=OWNER), type=3,
                               message=SimpleNamespace(author=SimpleNamespace(id=FRI)),
                               data={'custom_id': f'fri:tell:{job_id}'})
    other_dm = SimpleNamespace(guild_id=None, user=SimpleNamespace(id=MEMBER), type=3,
                               message=SimpleNamespace(author=SimpleNamespace(id=FRI)),
                               data={'custom_id': f'fri:tell:{job_id}'})
    assert owner_dm_component(owner_dm, FRI, OWNER, TELL_ID)
    assert not owner_dm_component(other_dm, FRI, OWNER, TELL_ID)
