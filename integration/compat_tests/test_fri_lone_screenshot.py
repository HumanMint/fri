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


def test_two_pictures_in_a_row_get_one_answer_on_the_first_that_sees_the_newer(monkeypatch, tmp_path):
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
            assert older_texts == [REPLY] and texts == []  # The first, the one waiting, answers; it sees the newer.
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
                await asyncio.wait_for(grouped(w.agent, shot), 5)
                assert not first.done()  # Only words end its wait: it's answered, with the picture, when that ends.
                released.set()
                await asyncio.wait_for(asyncio.gather(first, second), 5)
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


# Review round 1: real time, the normal debounce and the 8 s wait for words, with reads held as noted.

FIRST, SECOND, THIRD = 'first response', 'second response', 'third response'


def answering(event, target):
    event.reference = SimpleNamespace(message_id=target.id, channel_id=event.channel.id, resolved=target)
    return event


async def in_real_time(monkeypatch, tmp_path, body):
    """`body(w, send)`, where `send(event, hold)` hands an event to Fri with its revision read held `hold` s.
    Once every handling is done: the world, each event's delivered texts and when its handling finished."""
    w = await world(monkeypatch, tmp_path, [FIRST, SECOND, THIRD])
    monkeypatch.setattr('fri.fri_agent.asyncio.sleep', REAL_SLEEP)
    monkeypatch.setattr('fri.fri_agent.REST_SECONDS', 8)
    holds, tasks, texts, done = {}, [], {}, {}
    held_reads(w.agent, holds)
    start = time.monotonic()

    async def send(event, hold=0):
        texts[event.id] = delivered(event)
        job = asyncio.create_task(w.agent.handle(event))
        job.add_done_callback(lambda _: done.setdefault(event.id, time.monotonic()-start))
        if hold:
            holds[job] = hold
        tasks.append(job)
        await REAL_SLEEP(0)
        return job
    try:
        await body(w, send)
        await asyncio.wait_for(asyncio.gather(*tasks), 30)
        await settled(w.agent)
    except BaseException:
        await w.fri.close()
        raise
    return w, texts, done


def answers(texts):
    return [text for said in texts.values() for text in said]


def notices(texts):
    return [text for text in answers(texts) if text not in (FIRST, SECOND, THIRD)]


@pytest.mark.parametrize('caption', [True, False])
def test_a_slow_read_never_makes_the_older_picture_the_one_seen(monkeypatch, tmp_path, caption):
    """B1: the older picture's read finishes after the newer one's."""
    async def body(w, send):
        await send(w.dm(attachments=[picture(DM, name='older.png')]), 0.4)
        await REAL_SLEEP(0.1)
        await send(w.dm(attachments=[picture(DM)]))
        if caption:
            await REAL_SLEEP(0.5)
            await send(w.dm('which button do i click?'))

    async def scenario():
        w, texts, _ = await in_real_time(monkeypatch, tmp_path, body)
        try:
            assert notices(texts) == [] and answers(texts) == [FIRST] and len(saves(w)) == 1
            assert len(w.sent) == 1 and looked_at(w.sent[0]) and not looked_at(w.sent[0], image_data('older.png'))
        finally:
            await w.fri.close()
    asyncio.run(scenario())


def test_hey_a_picture_and_a_question_get_one_answer_even_with_the_greeting_slow(monkeypatch, tmp_path):
    """B2: 'hey', a picture at 0.15 s and a question at 0.45 s, with any model call for 'hey' held 0.65 s."""
    async def body(w, send):
        model = w.fri.chat_once

        async def slow_greeting(text, context):
            if text == 'hey':
                await REAL_SLEEP(0.65)
            return await model(text, context)
        w.fri.chat_once = slow_greeting
        await send(w.dm('hey'))
        await REAL_SLEEP(0.15)
        await send(w.dm(attachments=[picture(DM)]))
        await REAL_SLEEP(0.3)
        await send(w.dm('which button do i click?'))

    async def scenario():
        w, texts, _ = await in_real_time(monkeypatch, tmp_path, body)
        try:
            assert notices(texts) == [] and answers(texts) == [FIRST]
            assert len(w.sent) == 1 and looked_at(w.sent[0])
            assert [body['input'] for body in saves(w)] == ['which button do i click?']
            assert w.accepted.count('/chat/turn') == 1
        finally:
            await w.fri.close()
    asyncio.run(scenario())


@pytest.mark.parametrize('target', ['spoiler', 'gallery'])
def test_a_mention_and_a_picture_in_its_burst_are_answered_as_the_mention_is(monkeypatch, tmp_path, target):
    """B3: a mention replying to another member's post Fri can't look at, then a picture replying to Fri."""
    mention = None

    async def body(w, send):
        nonlocal mention
        said = w.message('what are you looking at?', user=99, age=20)
        said.author.bot = True
        theirs = w.message('reference', user=30, age=10, attachments=(
            [picture(1, name='older.png', spoiler=True)] if target == 'spoiler' else
            [picture(1, name=f'other{n}.png') for n in range(3)]))
        mention = answering(w.message('<@99> which button do i click?'), theirs)
        await send(mention)
        await REAL_SLEEP(0.2)
        await send(answering(w.message('', attachments=[picture(1)]), said))

    async def scenario():
        w, texts, _ = await in_real_time(monkeypatch, tmp_path, body)
        try:
            assert notices(texts) == [] and texts[mention.id] == [FIRST] and answers(texts) == [FIRST]
            assert [body['source']['id'] for body in saves(w)] == [str(mention.id)]
            assert w.accepted.count('/chat/turn') == 1
        finally:
            await w.fri.close()
    asyncio.run(scenario())


def test_a_picture_answered_with_its_caption_holds_up_nothing_after(monkeypatch, tmp_path):
    """B4: once the caption's turn has answered the picture with it, the member's next message elsewhere is
    handled in the usual time (1.68 s on the base, 6.81 s when the picture kept waiting)."""
    took = None

    async def body(w, send):
        nonlocal took
        caption = await send(w.dm('which button do i click?'))
        await REAL_SLEEP(0.3)
        await send(w.dm(attachments=[picture(DM)]))
        await caption
        started = time.monotonic()
        await (await send(w.message('fri where is the village?')))
        took = time.monotonic()-started

    async def scenario():
        w, texts, _ = await in_real_time(monkeypatch, tmp_path, body)
        try:
            assert notices(texts) == [] and answers(texts) == [FIRST, SECOND]
            assert took < 4, took
            assert len(saves(w)) == 2 and nothing_left(w.agent)
        finally:
            await w.fri.close()
    asyncio.run(scenario())


def test_a_picture_whose_read_finishes_after_its_captions_holds_up_nothing(monkeypatch, tmp_path):
    """B4: the picture first with its read held 0.45 s, the caption at 0.15 s; answered in the usual time
    (1.84 s on the base, 8.65 s when the picture waited for words it already had)."""
    caption = None

    async def body(w, send):
        nonlocal caption
        await send(w.dm(attachments=[picture(DM)]), 0.45)
        await REAL_SLEEP(0.15)
        caption = w.dm('which button do i click?')
        await send(caption)

    async def scenario():
        w, texts, done = await in_real_time(monkeypatch, tmp_path, body)
        try:
            assert notices(texts) == [] and texts[caption.id] == [FIRST] and answers(texts) == [FIRST]
            assert len(w.sent) == 1 and looked_at(w.sent[0])
            assert done[caption.id] < 4.5, done
        finally:
            await w.fri.close()
    asyncio.run(scenario())


def test_words_that_come_in_before_a_slow_picture_read_finishes_wait_no_extra_8_s(monkeypatch, tmp_path):
    """B5c: the picture's read held 9.1 s, its words at 8.41 s: one answer, at the words' usual time (about
    10.1 s on the base; 17.31 s with an extra wait)."""
    caption = None

    async def body(w, send):
        nonlocal caption
        await send(w.dm(attachments=[picture(DM)]), 9.1)
        await REAL_SLEEP(8.41)
        caption = w.dm('which button do i click?')
        await send(caption)

    async def scenario():
        w, texts, done = await in_real_time(monkeypatch, tmp_path, body)
        try:
            assert notices(texts) == [] and texts[caption.id] == [FIRST] and answers(texts) == [FIRST]
            assert len(saves(w)) == 1 and done[caption.id] < 13, done
        finally:
            await w.fri.close()
    asyncio.run(scenario())


def test_a_caption_whose_read_ends_after_the_pictures_wait_gets_its_own_answer(monkeypatch, tmp_path):
    """B5a, a stated limit: the picture at 0 s, its caption at 4.22 s with its read held 4.4 s, past the
    picture's 8 s wait. Each gets its own answer, as a bare hello and a slow question do."""
    async def body(w, send):
        await send(w.dm(attachments=[picture(DM)]))
        await REAL_SLEEP(4.22)
        await send(w.dm('which button do i click?'), 4.4)

    async def scenario():
        w, texts, _ = await in_real_time(monkeypatch, tmp_path, body)
        try:
            assert notices(texts) == [] and sorted(answers(texts)) == [FIRST, SECOND]
            assert len(saves(w)) == 2 and w.accepted.count('/chat/turn') == 2 and nothing_left(w.agent)
        finally:
            await w.fri.close()
    asyncio.run(scenario())
