"""A picture sent to Fri without words, through the real admission path, the in-repo controller and a scripted
reply model: words answer, and a wordless picture goes with the words in its burst."""
import asyncio
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import discord
import pytest

from compat_tests.mention_helpers import gated_debounce
from compat_tests.test_fri_small_snags import configured_world, paths, settled
from compat_tests.test_fri_times import delivered, shown
from fri.state.control_store import COMMANDS, Controls

REAL_SLEEP = asyncio.sleep  # Before any test patches it.
DM = 900
REPLY = 'thats a cursed screenshot'
SEEN = 'data:image/png;base64,aGVsbG8='


def image_data(name):
    return 'data:image/png;base64,' + {'shot.png': 'aGVsbG8=', 'older.png': 'b2xkZXI='}.get(name, 'b3RoZXI=')


def picture(channel, kind='image/png', name='shot.png', spoiler=False):
    return SimpleNamespace(url=f'https://cdn.discordapp.com/attachments/{channel}/1/{name}', content_type=kind,
                           size=100, width=100, height=100, is_spoiler=lambda: spoiler)


async def world(monkeypatch, tmp_path, replies=(REPLY,)):
    fri, agent, store, channel, message, calls, rows, sent = await configured_world(monkeypatch, tmp_path, list(replies))
    monkeypatch.setattr('fri.fri_images.load_image', AsyncMock(
        side_effect=lambda url, *args, **kwargs: image_data(url.rsplit('/', 1)[-1])))

    async def history(*, limit=100, before=None, after=None, oldest_first=None):
        found = sorted((m for m in rows.values() if m.channel is dm and (before is None or m.id < before.id)),
                       key=lambda m: m.id, reverse=not oldest_first)
        for item in found[:limit]:
            yield item
    dm = Mock(spec=discord.DMChannel, guild=None, id=DM, recipient=SimpleNamespace(id=20), history=history)
    dm.typing, dm.name = channel.typing, 'dm'
    dm.fetch_message = channel.fetch_message
    fri.get_channel = lambda cid: {1: channel, DM: dm}.get(cid)

    def dm_message(text='', **options):
        item = message(text, **options)
        item.channel, item.guild = dm, None
        return item

    accepted, api = [], fri.api

    async def checked(method, path, payload=None):  # What the controller accepted.
        result = await api(method, path, payload)
        accepted.append(path)
        return result
    fri.api = checked
    return SimpleNamespace(fri=fri, agent=agent, store=store, channel=channel, message=message, dm=dm_message,
                           calls=calls, rows=rows, sent=sent, accepted=accepted)


def saves(w):
    return [body for path, body in w.calls if path == '/chat/turn']


def looked_at(request, seen=SEEN):
    content = request['input'][-1]['content']
    return isinstance(content, list) and {'type': 'input_image', 'image_url': seen, 'detail': 'auto'} in content


async def until(check, seconds=3):
    for _ in range(int(seconds*100)):
        if check():
            return True
        await REAL_SLEEP(0.01)
    return False


async def summoned(agent, key):
    """Whether the message waiting for the rest (see Agent.rest_of) started waiting."""
    return await until(lambda: key in agent.summons)


def held_reads(agent, holds):
    """Hold the privacy revision read of the handling task named in `holds` (task: seconds or an Event), once."""
    real = agent.revision

    async def revision(user):
        hold = holds.pop(asyncio.current_task(), None)
        if isinstance(hold, asyncio.Event):
            await hold.wait()
        elif hold:
            await REAL_SLEEP(hold)
        return await real(user)
    agent.revision = revision


def nothing_left(agent, key=(DM, 20)):
    return not agent.bursts.rows.get(key) and key not in agent.pending and key not in agent.summons


# (a), (b): a lone picture is answered once, with the picture, and saved as 'hey'.

@pytest.mark.parametrize('where', ['dm', 'reply to fri'])
def test_a_lone_picture_is_answered_once_with_the_picture_and_saved_as_hey(monkeypatch, tmp_path, where):
    async def scenario():
        w = await world(monkeypatch, tmp_path)
        try:
            if where == 'dm':
                event = w.dm(attachments=[picture(DM)])
            else:
                said = w.message('show me then', user=99, age=20)
                event = w.message('', attachments=[picture(1)])
                event.reference = SimpleNamespace(message_id=said.id, channel_id=1, resolved=said)
            texts = delivered(event)
            await w.agent.handle(event)
            await settled(w.agent)
            assert texts == [REPLY]
            assert len(w.sent) == 1 and looked_at(w.sent[0]) and shown(w.sent[0])['message'] == 'hey'
            assert [body['input'] for body in saves(w)] == ['hey'] and w.accepted.count('/chat/turn') == 1
        finally:
            await w.fri.close()
    asyncio.run(scenario())


# (c): unchanged.

@pytest.mark.parametrize('dedicated', [False, True])
def test_an_uncaptioned_picture_in_a_server_channel_not_replying_to_fri_only_joins_the_live_view(
        monkeypatch, tmp_path, dedicated):
    async def scenario():
        w = await world(monkeypatch, tmp_path)
        w.agent.dedicated = 1 if dedicated else 0
        try:
            event = w.message('', attachments=[picture(1)])
            texts = delivered(event)
            await w.agent.handle(event)
            await settled(w.agent)
            assert w.sent == [] and texts == []
            assert [row['text'] for row in w.agent.recent[1] if row['id'] == str(event.id)] == ['']
        finally:
            await w.fri.close()
    asyncio.run(scenario())


def gif(event):
    event.attachments = [picture(DM, 'image/gif', 'dance.gif')]


def sticker(event):
    event.stickers = [SimpleNamespace(id=5, name='wave')]


def forward(event):
    event.message_snapshots = [SimpleNamespace(content='a post from elsewhere')]


def spoilered(event):
    event.attachments = [picture(DM, spoiler=True)]


def three_pictures(event):
    event.attachments = [picture(DM, name=f'shot{n}.png') for n in range(3)]


def video(event):
    event.attachments = [picture(DM, 'video/mp4', 'clip.mp4')]


@pytest.mark.parametrize('only', [gif, sticker, forward, spoilered, three_pictures, video])
def test_a_dm_with_nothing_fri_can_see_is_still_dropped(monkeypatch, tmp_path, only):
    async def scenario():
        w = await world(monkeypatch, tmp_path)
        try:
            event = w.dm()
            only(event)
            texts = delivered(event)
            await w.agent.handle(event)
            await settled(w.agent)
            assert w.sent == [] and texts == [] and '/chat/turn' not in paths(w.calls)
        finally:
            await w.fri.close()
    asyncio.run(scenario())


def test_a_bots_uncaptioned_picture_replying_to_fri_is_not_answered(monkeypatch, tmp_path):
    async def scenario():
        w = await world(monkeypatch, tmp_path)
        try:
            said = w.message('show me then', user=99, age=20)
            event = w.message('', user=40, attachments=[picture(1)])
            event.author.bot = True
            event.reference = SimpleNamespace(message_id=said.id, channel_id=1, resolved=said)
            texts = delivered(event)
            await w.agent.handle(event)
            await settled(w.agent)
            assert w.sent == [] and texts == [] and '/chat/turn' not in paths(w.calls)
        finally:
            await w.fri.close()
    asyncio.run(scenario())


# (d): the checks a text message gets. A lone picture's outcome is the same post captioned 'hey'.

async def outcome(w, event, texts):
    await settled(w.agent)
    return (texts, [looked_at(request) for request in w.sent], [shown(request)['message'] for request in w.sent],
            [body['input'] for body in saves(w)], w.accepted.count('/chat/turn'))


async def as_captioned_hey(monkeypatch, tmp_path, run):
    """`run(w, event, texts)` for the lone DM picture and for the same picture captioned 'hey'; both outcomes."""
    results = []
    for caption in ('', 'hey'):
        path = tmp_path/(caption or 'bare')
        path.mkdir()
        w = await world(monkeypatch, path)
        try:
            results.append(await run(w, caption))
        finally:
            await w.fri.close()
    return results


def test_a_lone_picture_with_memory_off_goes_as_hey_captioned_does(monkeypatch, tmp_path):
    async def run(w, caption):
        w.store.personal_control('20', 'disable')
        event = w.dm(caption, attachments=[picture(DM)])
        texts = delivered(event)
        await w.agent.handle(event)
        return await outcome(w, event, texts)

    async def scenario():
        bare, captioned = await as_captioned_hey(monkeypatch, tmp_path, run)
        assert bare == captioned and bare[0] == [REPLY]
    asyncio.run(scenario())


def test_a_lone_dm_picture_from_before_an_erasure_is_dropped(monkeypatch, tmp_path):
    async def scenario():
        w = await world(monkeypatch, tmp_path)
        real = w.agent.profile

        async def erased_just_now(*args, **kwargs):
            return {**await real(*args, **kwargs), 'enabled': True, 'erased_at': time.time(),
                    'erased_at_discord': time.time()}
        w.agent.profile = erased_just_now
        try:
            event = w.dm(attachments=[picture(DM)], age=60)
            texts = delivered(event)
            await w.agent.handle(event)
            await settled(w.agent)
            assert w.sent == [] and texts == [] and '/chat/turn' not in paths(w.calls)
        finally:
            await w.fri.close()
    asyncio.run(scenario())


async def changed_while_it_waits(w, caption, change):
    released, debounce, grouped = gated_debounce()
    event = w.dm(caption, attachments=[picture(DM)], age=1)
    texts = delivered(event)
    try:
        with patch('fri.fri_agent.asyncio.sleep', new=debounce):
            waiting = asyncio.create_task(w.agent.handle(event))
            await asyncio.wait_for(grouped(w.agent, event), 5)
            await change(w, event)
            released.set()
            await asyncio.wait_for(waiting, 10)
    finally:
        released.set()
    return await outcome(w, event, texts)


async def memory_off_and_on(w, event):
    w.store.personal_control('20', 'disable')
    w.store.personal_control('20', 'enable')


async def edited(w, event):
    current = SimpleNamespace(id=event.id, channel=event.channel, guild=None, content='nvm', author=event.author,
                              attachments=event.attachments, embeds=[], webhook_id=None,
                              edited_at=discord.utils.utcnow())
    w.rows[event.id] = current
    await w.fri.on_raw_message_edit(SimpleNamespace(channel_id=DM, message=current))


@pytest.mark.parametrize('change', [memory_off_and_on, edited])
def test_a_lone_picture_changed_while_it_waits_goes_as_hey_captioned_does(monkeypatch, tmp_path, change):
    async def scenario():
        bare, captioned = await as_captioned_hey(
            monkeypatch, tmp_path, lambda w, caption: changed_while_it_waits(w, caption, change))
        assert bare == captioned
    asyncio.run(scenario())


def test_a_lone_dm_picture_deleted_while_it_waits_is_dropped(monkeypatch, tmp_path):
    async def scenario():
        w = await world(monkeypatch, tmp_path)
        released, debounce, _ = gated_debounce()
        try:
            event = w.dm(attachments=[picture(DM)])
            texts = delivered(event)
            with patch('fri.fri_agent.asyncio.sleep', new=debounce):
                waiting = asyncio.create_task(w.agent.handle(event))
                assert await summoned(w.agent, (DM, 20))
                del w.rows[event.id]
                w.agent.unsend(DM, [event.id])
                released.set()
                await asyncio.wait_for(waiting, 5)
            await settled(w.agent)
            assert w.sent == [] and texts == [] and '/chat/turn' not in paths(w.calls)
        finally:
            released.set()
            await w.fri.close()
    asyncio.run(scenario())


# (e): the review scenarios.

def test_a_held_caption_read_then_a_picture_get_one_answer_that_sees_the_picture(monkeypatch, tmp_path):
    """Both come in together with their privacy reads held, released in arrival order before the debounce ends."""
    async def scenario():
        w = await world(monkeypatch, tmp_path)
        released, debounce, grouped = gated_debounce()
        holds, gates = {}, [asyncio.Event(), asyncio.Event()]
        held_reads(w.agent, holds)
        caption = w.dm('look at this')
        shot = w.dm(attachments=[picture(DM)])
        texts, shot_texts = delivered(caption), delivered(shot)
        try:
            with patch('fri.fri_agent.asyncio.sleep', new=debounce):
                first = asyncio.create_task(w.agent.handle(caption))
                holds[first] = gates[0]
                second = asyncio.create_task(w.agent.handle(shot))
                holds[second] = gates[1]
                await REAL_SLEEP(0.1)
                gates[0].set()
                await asyncio.wait_for(grouped(w.agent, caption), 5)
                gates[1].set()
                await asyncio.wait_for(grouped(w.agent, shot), 5)
                released.set()
                await asyncio.wait_for(asyncio.gather(first, second), 10)
            await settled(w.agent)
            assert texts == [REPLY] and shot_texts == []
            assert len(w.sent) == 1 and looked_at(w.sent[0]) and shown(w.sent[0])['message'] == 'look at this'
            assert [body['input'] for body in saves(w)] == ['look at this'] and w.accepted.count('/chat/turn') == 1
        finally:
            released.set()
            for gate in gates:
                gate.set()
            await w.fri.close()
    asyncio.run(scenario())


def test_a_lone_dm_picture_can_get_a_clarifying_question(monkeypatch, tmp_path):
    async def scenario():
        w = await world(monkeypatch, tmp_path,
                        [{'action': {'kind': 'clarify', 'goal': 'play', 'topic': '', 'question': 'what song?'}}])
        Controls(w.store).poll(list(COMMANDS))  # Gene says it can play.
        try:
            event = w.dm(attachments=[picture(DM)])
            texts = delivered(event)
            await w.agent.handle(event)
            await settled(w.agent)
            assert texts == ['what song?']
            assert [body['input'] for body in saves(w)] == ['hey'] and w.accepted.count('/chat/turn') == 1
            assert w.store.chat_context('123', f'private:{DM}', '20')['pending']['question'] == 'what song?'
        finally:
            await w.fri.close()
    asyncio.run(scenario())


def test_a_slow_caption_read_then_a_picture_in_real_time_get_one_answer(monkeypatch, tmp_path):
    """Real time and the normal debounce: the caption's read takes 4.35 s, the picture arrives at 4.37 s and its
    own read takes 0.85 s, so it joins the caption's burst after that burst's window has closed for newcomers."""
    async def scenario():
        w = await world(monkeypatch, tmp_path)
        monkeypatch.setattr('fri.fri_agent.asyncio.sleep', REAL_SLEEP)
        monkeypatch.setattr('fri.fri_agent.REST_SECONDS', 8)
        holds = {}
        held_reads(w.agent, holds)
        caption = w.dm('look at this')
        texts = delivered(caption)
        try:
            first = asyncio.create_task(w.agent.handle(caption))
            holds[first] = 4.35
            await REAL_SLEEP(4.37)
            shot = w.dm(attachments=[picture(DM)])
            shot_texts = delivered(shot)
            second = asyncio.create_task(w.agent.handle(shot))
            holds[second] = 0.85
            await asyncio.wait_for(asyncio.gather(first, second), 30)
            await settled(w.agent)
            assert texts == [REPLY] and shot_texts == []
            assert len(w.sent) == 1 and looked_at(w.sent[0])
            assert [body['input'] for body in saves(w)] == ['look at this'] and w.accepted.count('/chat/turn') == 1
        finally:
            await w.fri.close()
    asyncio.run(scenario())


# (f), (h): inside the burst window, one answer that had both.

def test_a_caption_then_a_picture_get_one_answer_staged_and_saved_as_the_caption(monkeypatch, tmp_path):
    async def scenario():
        w = await world(monkeypatch, tmp_path)
        released, debounce, grouped = gated_debounce()
        caption = w.dm('what even is this error')
        shot = w.dm(attachments=[picture(DM)])
        texts, shot_texts = delivered(caption), delivered(shot)
        try:
            with patch('fri.fri_agent.asyncio.sleep', new=debounce):
                first = asyncio.create_task(w.agent.handle(caption))
                await asyncio.wait_for(grouped(w.agent, caption), 5)
                second = asyncio.create_task(w.agent.handle(shot))
                await asyncio.wait_for(grouped(w.agent, shot), 5)
                released.set()
                await asyncio.wait_for(asyncio.gather(first, second), 10)
            await settled(w.agent)
            assert texts == [REPLY] and shot_texts == []
            assert len(w.sent) == 1 and looked_at(w.sent[0])
            assert shown(w.sent[0])['message'] == 'what even is this error'
            staged = [body for path, body in w.calls if path == '/chat/turn/check']
            for body in (staged[-1], *saves(w)):
                assert body['input'] == 'what even is this error'
                assert [(row['source']['id'], row['text']) for row in body['burst']] == [
                    (str(caption.id), 'what even is this error')]
            assert len(saves(w)) == 1 and w.accepted.count('/chat/turn') == 1
        finally:
            released.set()
            await w.fri.close()
    asyncio.run(scenario())


@pytest.mark.parametrize('apart', [0, 6])
def test_a_picture_then_its_caption_get_one_answer_that_had_both(monkeypatch, tmp_path, apart):
    """Inside the burst window, or 6 s later: past it, but inside the picture's wait for its words."""
    async def scenario():
        w = await world(monkeypatch, tmp_path)
        released, debounce, _ = gated_debounce()
        shot = w.dm(attachments=[picture(DM)])
        caption = w.dm('what even is this error')
        shot_texts, texts = delivered(shot), delivered(caption)
        try:
            with patch('fri.fri_agent.asyncio.sleep', new=debounce):
                first = asyncio.create_task(w.agent.handle(shot))
                assert await summoned(w.agent, (DM, 20))
                group = w.agent.bursts.rows[DM, 20][-1]
                group[0] = (group[0][0]-apart, *group[0][1:])
                second = asyncio.create_task(w.agent.handle(caption))
                await asyncio.wait_for(first, 5)
                released.set()
                await asyncio.wait_for(second, 5)
            await settled(w.agent)
            assert shot_texts == [] and texts == [REPLY]
            assert len(w.sent) == 1 and looked_at(w.sent[0])
            assert shown(w.sent[0])['message'] == 'what even is this error'
            assert [body['input'] for body in saves(w)] == ['what even is this error']
        finally:
            released.set()
            await w.fri.close()
    asyncio.run(scenario())


def test_two_pictures_in_a_row_get_one_answer_that_sees_the_newer(monkeypatch, tmp_path):
    async def scenario():
        w = await world(monkeypatch, tmp_path)
        released, debounce, grouped = gated_debounce()
        older = w.dm(attachments=[picture(DM, name='older.png')])
        newer = w.dm(attachments=[picture(DM)])
        older_texts, texts = delivered(older), delivered(newer)
        try:
            with patch('fri.fri_agent.asyncio.sleep', new=debounce):
                first = asyncio.create_task(w.agent.handle(older))
                assert await summoned(w.agent, (DM, 20))
                second = asyncio.create_task(w.agent.handle(newer))
                await asyncio.wait_for(grouped(w.agent, newer), 5)
                released.set()
                await asyncio.wait_for(asyncio.gather(first, second), 10)
            await settled(w.agent)
            assert older_texts == [] and texts == [REPLY]
            assert len(w.sent) == 1 and looked_at(w.sent[0]) and not looked_at(w.sent[0], image_data('older.png'))
            assert [body['input'] for body in saves(w)] == ['hey']
        finally:
            released.set()
            await w.fri.close()
    asyncio.run(scenario())


def test_hey_then_a_picture_get_one_answer_with_the_picture(monkeypatch, tmp_path):
    async def scenario():
        w = await world(monkeypatch, tmp_path)
        released, debounce, grouped = gated_debounce()
        hello = w.dm('hey')
        shot = w.dm(attachments=[picture(DM)])
        texts, shot_texts = delivered(hello), delivered(shot)
        try:
            with patch('fri.fri_agent.asyncio.sleep', new=debounce):
                first = asyncio.create_task(w.agent.handle(hello))
                assert await summoned(w.agent, (DM, 20))
                second = asyncio.create_task(w.agent.handle(shot))
                await asyncio.wait_for(first, 5)  # The picture is the rest it waited for.
                released.set()
                await asyncio.wait_for(second, 5)
            await settled(w.agent)
            assert texts == [REPLY] and shot_texts == []
            assert len(w.sent) == 1 and looked_at(w.sent[0])
            assert [body['input'] for body in saves(w)] == ['hey'] and nothing_left(w.agent)
        finally:
            released.set()
            await w.fri.close()
    asyncio.run(scenario())


# (g): a picture that joins only after its caption's turn took the burst gets its own answer.

@pytest.mark.parametrize('late', ['after the turn', 'read held past the debounce'])
def test_a_picture_after_its_captions_turn_took_the_burst_gets_its_own_answer(monkeypatch, tmp_path, late):
    async def scenario():
        w = await world(monkeypatch, tmp_path, [REPLY, 'still cursed'])
        holds, gate = {}, asyncio.Event()
        held_reads(w.agent, holds)
        caption = w.dm('look at this')
        shot = w.dm(attachments=[picture(DM)])
        texts, shot_texts = delivered(caption), delivered(shot)
        try:
            first = asyncio.create_task(w.agent.handle(caption))
            if late == 'after the turn':  # Well inside the burst window, after the caption's turn took it.
                await asyncio.wait_for(first, 10)
                second = asyncio.create_task(w.agent.handle(shot))
            else:
                second = asyncio.create_task(w.agent.handle(shot))
                holds[second] = gate
                await asyncio.wait_for(first, 10)
                gate.set()
            await asyncio.wait_for(second, 10)
            await settled(w.agent)
            assert texts == [REPLY] and shot_texts == ['still cursed']
            assert len(w.sent) == 2 and looked_at(w.sent[1])
            assert [body['input'] for body in saves(w)] == ['look at this', 'hey']
            assert w.accepted.count('/chat/turn') == 2 and nothing_left(w.agent)
        finally:
            gate.set()
            await w.fri.close()
    asyncio.run(scenario())


# (i): with words in every row, the rest coming after the burst window still leaves the bare hello to it.

def test_a_bare_hello_whose_rest_comes_after_the_burst_window_is_left_to_the_rest(monkeypatch, tmp_path):
    async def scenario():
        w = await world(monkeypatch, tmp_path)
        released, debounce, _ = gated_debounce()
        hello = w.dm('fri')
        question = w.dm('what even is this error')
        hello_texts, texts = delivered(hello), delivered(question)
        try:
            with patch('fri.fri_agent.asyncio.sleep', new=debounce):
                first = asyncio.create_task(w.agent.handle(hello))
                assert await summoned(w.agent, (DM, 20))
                group = w.agent.bursts.rows[DM, 20][-1]
                group[0] = (group[0][0]-6, *group[0][1:])  # Past the burst window, inside the wait.
                second = asyncio.create_task(w.agent.handle(question))
                await asyncio.wait_for(first, 5)
                assert w.agent.bursts.group(hello) is None  # Dropped: the rest came separately.
                released.set()
                await asyncio.wait_for(second, 5)
            await settled(w.agent)
            assert hello_texts == [] and texts == [REPLY] and len(w.sent) == 1
            assert [(body['input'], body['burst']) for body in saves(w)] == [('what even is this error', [])]
        finally:
            released.set()
            await w.fri.close()
    asyncio.run(scenario())
