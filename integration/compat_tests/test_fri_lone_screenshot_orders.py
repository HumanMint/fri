"""Every order of a bare hello, words, wordless pictures and deletes in a DM, through Agent.handle on a virtual
clock, against an independent model of the admission rules; and the round 2 review's two cases in real time.

By default the model's properties are checked over all 7,815 orders, and the orders in DEFAULT_ORDERS run through
Agent.handle (about a minute in all). FRI_ORDER_TEST=full runs all 7,815 through it (about 45 minutes).
ORDER_EXPECT=main compares with the model's main rules instead of the fix's (and only records the fix's properties).
ORDER_RESULTS names a file that gets one JSON line per order. Orders share a controller in chunks, each with its
own Fri, Agent, member and DM; ORDER_WORLD=fresh gives each its own controller too."""
import asyncio
import base64
import heapq
import json
import os
import time
from collections import Counter
from types import SimpleNamespace
from unittest.mock import AsyncMock

import discord
import pytest

from compat_tests.test_fri_lone_screenshot import (
    DM,
    REAL_SLEEP,
    delivered,
    in_real_time,
    looked_at,
    picture,
    saves,
    settled,
    world,
)
from fri.state.api import create_app
from fri.state.fri_agent_store import AgentStore

REST, DEBOUNCE, WINDOW = 8.0, 1.5, 5.0
GAPS = (0.2, 2.0, 5.4)  # Inside the debounce; inside the burst window; outside it, inside a bare hello's wait.
SEPARATORS = {0.2: ' ', 2.0: ' .. ', 5.4: ' ||| '}
TEXTS = {'H': 'hey', 'W': 'which button do i click?', 'P': ''}
EXPECT = os.environ.get('ORDER_EXPECT', 'fix')


# The orders.

def orders(longest=4):
    """Every order of 1 to `longest` events, each (gap before it, kind, target): H, W or P a message, D the delete
    of an earlier message still live (target: its index among the messages)."""
    def grow(prefix, live):
        if prefix:
            yield tuple(prefix)
        if len(prefix) == longest:
            return
        sent = sum(1 for event in prefix if event[1] != 'D')
        for gap in (GAPS if prefix else (0,)):
            for kind in 'HWP':
                yield from grow(prefix + [(gap, kind, None)], live + [sent])
            for target in live:
                yield from grow(prefix + [(gap, 'D', target)], [i for i in live if i != target])
    return list(grow([], []))


def order_name(order):
    out, sent = [], 0
    for gap, kind, target in order:
        out.append(('' if not out else SEPARATORS[gap]) + (f'D{target}' if kind == 'D' else f'{kind}{sent}'))
        sent += kind != 'D'
    return ''.join(out)


def timeline(order):
    """(time, kind, target) per event, times in seconds from the first."""
    at, events = 0.0, []
    for gap, kind, target in order:
        at = round(at + gap, 3)
        events.append((at, kind, target))
    return events


ORDERS = orders()
NUMBER = {order: n for n, order in enumerate(ORDERS)}
# Orders the code before the fix got wrong, by a fixed stride through each kind of failure (answers that differed
# only; an extra answer, as R2-1; a burst left behind, with or without a picture unanswered, as R2-2; fewer answers
# than main), and the review's two cases as the gap set has them (R2-1, R2-2).
DEFAULT_ORDERS = (
    'H0 H1 H2 ||| P3', 'H0 W1 P2 D2', 'H0 P1 .. P2 ||| P3', 'H0 D0 .. P1 ||| P2', 'H0 .. H1 ||| P2 ||| D1',
    'H0 .. P1 D1 .. W2', 'H0 .. P1 ||| P2 ||| D1', 'H0 ||| H1 .. P2 ||| D2', 'H0 ||| P1 P2 D2',
    'H0 ||| P1 .. P2 ||| D2', 'H0 ||| P1 ||| H2 ||| D1', 'H0 ||| P1 ||| P2 .. W3', 'H0 ||| P1 ||| D1 .. H2',
    'W0 H1 ||| P2 D0', 'W0 P1 D0 ||| W2', 'W0 .. H1 P2 ||| P3', 'W0 .. W1 .. H2 ||| P3', 'W0 .. P1 ||| P2 .. D2',
    'W0 ||| H1 ||| H2 ||| P3', 'W0 ||| P1 D0 ||| P2', 'W0 ||| D0 P1 ||| P2', 'P0 H1 ||| P2 ||| D1',
    'P0 P1 .. P2 .. D2', 'P0 D0 .. H1 ||| P2', 'P0 .. H1 ||| P2 ||| D0', 'P0 .. P1 .. H2 ||| P3',
    'P0 .. P1 ||| D1 .. H2', 'P0 ||| H1 ||| P2', 'P0 ||| P1 H2 .. H3', 'P0 ||| P1 P2 P3', 'P0 ||| P1 .. H2 D2',
    'P0 ||| P1 .. W2 ||| D1', 'P0 ||| P1 .. D1 ||| P2', 'P0 ||| P1 ||| W2 .. W3', 'H0 H1 P2 D1',
    'H0 H1 .. P2 ||| D1', 'H0 P1 .. P2 .. D0', 'H0 P1 ||| D0', 'H0 .. H1 .. P2 .. D1', 'H0 .. P1 .. P2 D0',
    'H0 .. P1 ||| D0', 'H0 ||| P1 P2 .. D1', 'W0 H1 P2 ||| D1', 'W0 .. H1 P2 ||| D1', 'W0 .. P1 .. P2 .. D1',
    'W0 ||| H1 .. P2 ||| D1', 'P0 H1 P2 D1', 'P0 H1 .. P2 ||| D1', 'P0 P1 .. P2 .. D0', 'P0 P1 ||| D0',
    'P0 .. H1 .. P2 .. D1', 'P0 .. P1 .. P2 D0', 'H0 H1 ||| P2 H3', 'H0 P1 ||| P2 W3', 'H0 .. H1 ||| P2 .. H3',
    'H0 ||| H1 ||| P2 W3', 'H0 ||| P1 H2 W3', 'H0 ||| P1 H2 .. W3', 'H0 ||| P1 H2 ||| W3', 'H0 ||| P1 W2',
    'H0 ||| P1 W2 D2', 'H0 ||| P1 W2 ||| W3', 'H0 ||| P1 P2 H3', 'H0 ||| P1 D1 W2', 'H0 ||| P1 .. H2 W3',
    'H0 ||| P1 .. H2 .. W3', 'H0 ||| P1 .. H2 ||| H3', 'H0 ||| P1 .. H2 ||| D2', 'H0 ||| P1 .. W2 D1',
    'H0 ||| P1 .. W2 .. D0', 'H0 ||| P1 .. W2 ||| P3', 'H0 ||| P1 .. P2 W3', 'W0 H1 ||| P2 W3', 'W0 .. H1 ||| P2 W3',
    'H0 P1 .. D0 ||| H2', 'H0 P1 ||| P2 .. D0', 'H0 P1 ||| D0 .. H2', 'H0 P1 ||| D0 ||| W2', 'H0 .. P1 .. D0 ||| P2',
    'H0 .. P1 ||| D0 P2', 'H0 .. P1 ||| D0 ||| H2', 'P0 P1 .. D0 ||| W2', 'P0 P1 ||| D0 H2', 'P0 P1 ||| D0 .. W2',
    'P0 P1 ||| D0 ||| P2', 'P0 .. P1 ||| P2 D0', 'H0 ||| P1 W2 .. D1', 'P0 ||| P1 W2 .. D1', 'H0 ||| P1 W2 .. D2',
    'P0 ||| P1 W2 .. D2', 'H0 P1 .. D0 P2',
)
RUN = ORDERS if os.environ.get('FRI_ORDER_TEST') == 'full' else [o for o in ORDERS if order_name(o) in DEFAULT_ORDERS]
assert len(RUN) in (len(ORDERS), len(DEFAULT_ORDERS))
CHUNK = 100  # Orders sharing a controller.


# The model: the rules as written, independent of the code under test.

def expect(order, mode):
    """The answers under `mode` ('main' or 'fix'): each its source, its burst's messages and the picture it sees,
    with the burst drops, the deletes and what's left. Messages are numbered in sending order."""
    kinds, deleted, bursts, answers, drops = [], {}, [], [], []
    timers, woken, clock = {}, {}, iter(range(10**6))
    slot = None

    def words(i):
        return kinds[i] in 'HW'

    def burst_of(i):
        return next((b for b in bursts if i in b), None)

    def answering(b):
        if mode == 'main':
            return b[-1]
        worded = [i for i in b if words(i)]
        return worded[-1] if worded else b[0]

    def answers_its_burst(i):
        b = burst_of(i)
        return b is not None and answering(b) == i

    def sees(i, b):
        pictures = [r for r in b if kinds[r] == 'P']
        if pictures:
            return max(pictures)
        before = [j for j in range(i) if j not in deleted]
        return before[-1] if before and kinds[before[-1]] == 'P' else None

    def resume(i):
        nonlocal slot
        del timers[i]
        if slot == i:
            slot = None
        if not answers_its_burst(i):
            return
        b = burst_of(i)
        bursts.remove(b)
        if i in woken:
            drops.append({'reason': 'rest came separately', 'rows': list(b), 'seq': next(clock),
                          'taker': list(burst_of(woken[i]) or [])})
        else:
            answers.append({'source': i, 'rows': list(b), 'image': sees(i, b), 'seq': next(clock)})

    def run_timers(until):
        while timers and min(timers.values()) <= until:
            resume(min(timers, key=timers.get))

    starts = {}
    for at, kind, target in timeline(order):
        run_timers(at)
        if kind == 'D':
            deleted[target] = next(clock)
            b = burst_of(target)
            if b is not None:
                if answering(b) == target:
                    bursts.remove(b)
                    drops.append({'reason': 'message deleted', 'rows': list(b), 'seq': deleted[target], 'taker': []})
                else:
                    b.remove(target)
            continue
        i = len(kinds)
        kinds.append(kind)
        starts[i] = at
        if mode == 'main' and kind == 'P':
            continue  # Never admitted; only there for the pairing.
        if bursts and at - starts[bursts[-1][0]] <= WINDOW:
            bursts[-1].append(i)
        else:
            bursts.append([i])
        b = bursts[-1]
        wakes = True if mode == 'main' else answers_its_burst(i)
        waking = slot if wakes and slot is not None and slot != i else None
        if kind == 'H' or (kind == 'P' and len(b) == 1):
            slot = i
            timers[i] = at + REST
        else:
            timers[i] = at + DEBOUNCE
        if waking is not None:
            woken[waking] = i
            resume(waking)
    run_timers(float('inf'))
    return {'kinds': kinds, 'deleted': deleted, 'answers': answers, 'drops': drops,
            'left': [list(b) for b in bursts]}


def summary(result):
    return sorted((a['source'], tuple(sorted(a['rows'])), a['image']) for a in result['answers'])


def broken(result, main):
    """The properties `result` breaks, against the model's `main` answers for the same order."""
    kinds, deleted, answers = result['kinds'], result['deleted'], result['answers']
    out = []
    if 'P' not in kinds and summary(result) != summary(main):
        out.append('1 main parity')
    if any(n > 1 for n in Counter(x for a in answers for x in a['rows']).values()):
        out.append('2 never two')
    pictures_only = sum(1 for a in answers if all(kinds[x] == 'P' for x in a['rows']))
    if len(answers) - pictures_only > len(main['answers']):
        out.append('3 more than main')
    e1 = {x for d in result['drops'] if d['reason'] == 'message deleted' for x in d['rows']}

    def unanswered_after(d):
        """A burst dropped as 'rest came separately': the bursts that took over after it all ended without an
        answer, each dropped as 'rest came separately' in turn and the last by E1 with no answer after."""
        ended = next((e for e in result['drops'] if e['seq'] > d['seq'] and set(e['rows']) & set(d['taker'])), None)
        if ended is None:
            return False
        if ended['reason'] == 'message deleted':
            return not any(a['seq'] > ended['seq'] for a in answers)
        return ended['reason'] == 'rest came separately' and unanswered_after(ended)
    e2 = {x for d in result['drops'] if d['reason'] == 'rest came separately' and unanswered_after(d)
          for x in d['rows']}

    def covered(i, among):
        return any(i in a['rows'] or a['source'] > i for a in among)
    for i, kind in enumerate(kinds):
        if i in deleted or i in e1 | e2 or covered(i, answers):
            continue
        if covered(i, main['answers']):
            out.append(f'4 fewer than main: {i}')
        if kind == 'P':
            out.append(f'5 none for a picture: {i}')
    if result['left']:
        out.append('6 abandoned')
    if any(x is not None and x in deleted and deleted[x] < a['seq'] for a in answers for x in a['rows'] + [a['image']]):
        out.append('7 deleted answered')
    for a in answers:
        pictures = [x for x in a['rows'] if kinds[x] == 'P']
        if pictures and a['image'] != max(pictures):
            out.append('8 not the newest picture')
    return out


def comparable(result):
    """Each answer as (source, its burst's messages with words, the picture it saw)."""
    kinds = result['kinds']
    return sorted((a['source'], tuple(sorted(x for x in a['rows'] if kinds[x] in 'HW')), a['image'])
                  for a in result['answers'])


def test_the_models_fix_answers_keep_every_property():
    failing = []
    for order in ORDERS:
        if found := broken(expect(order, 'fix'), expect(order, 'main')):
            failing.append((order_name(order), found))
    assert len(ORDERS) == 7815
    assert failing == [], f'{len(failing)} orders, e.g. {failing[:10]}'


# The real run: Agent.handle on a virtual clock.

class Clock:
    """monotonic() for fri_agent and fri_conversation, and asyncio.sleep, on a test clock moved only by advance()."""

    def __init__(self):
        self.now, self.parked, self.count = time.monotonic(), [], 0

    def monotonic(self):
        return self.now

    async def sleep(self, delay, result=None):
        if delay <= 0:
            await REAL_SLEEP(0)
            return result
        wake = asyncio.get_running_loop().create_future()
        self.count += 1
        heapq.heappush(self.parked, (self.now + delay, self.count, wake))
        await wake  # A cancelled sleep cancels this, and advance() skips it.
        return result

    def due(self):
        while self.parked and self.parked[0][2].done():
            heapq.heappop(self.parked)
        return self.parked[0][0] if self.parked else None

    async def advance(self, until):
        while (at := self.due()) is not None and at <= until:
            _, _, wake = heapq.heappop(self.parked)
            self.now = max(self.now, at)
            wake.set_result(None)
            await settle()
        self.now = max(self.now, until)


class VirtualTime:
    def __init__(self, clock):
        self.monotonic = clock.monotonic

    def __getattr__(self, name):
        return getattr(time, name)


async def settle(bound=20000):
    """Run the loop until nothing is ready, or fail."""
    loop = asyncio.get_running_loop()
    for _ in range(bound):
        await REAL_SLEEP(0)
        if not loop._ready and not any(not h.cancelled() and h.when() <= loop.time() for h in loop._scheduled):
            return
    raise AssertionError('the loop never went quiet')


def picture_data(n):
    return 'data:image/png;base64,' + base64.b64encode(f'picture {n}'.encode()).decode()


def pictures_seen(request):
    content = request['input'][-1]['content']
    return [part['image_url'] for part in content if isinstance(part, dict) and part.get('type') == 'input_image'] \
        if isinstance(content, list) else []


SHARED = {}  # The chunk's controller app.
LAST_ID = [0]  # The highest message or reply ID any order used: a shared controller keeps every one's deletes.


class SetUp(AgentStore):
    def update(self, changes, version, actor):
        state = self.state()
        if all({**state['config'], **state}.get(key) == value for key, value in changes.items()):
            return None  # A shared controller set up already.
        return super().update(changes, version, actor)


async def run_order(monkeypatch, tmp_path, order):
    number = NUMBER[order]
    member, channel = 2000 + number, 1_000_000 + number  # Each order its own member and DM.
    if os.environ.get('ORDER_WORLD') != 'fresh':
        def shared(settings, chunk=number // CHUNK):
            if chunk not in SHARED:
                SHARED.clear()
                SHARED[chunk] = create_app(settings)
            return SHARED[chunk]
        monkeypatch.setattr('compat_tests.mention_helpers.create_app', shared)
        monkeypatch.setattr('compat_tests.mention_helpers.AgentStore', SetUp)
    w = await world(monkeypatch, tmp_path, [f'reply {n}' for n in range(1, 21)])
    clock, seq = Clock(), iter(range(10**6))
    monkeypatch.setattr('fri.fri_agent.time', VirtualTime(clock))
    monkeypatch.setattr('fri.fri_conversation.time', VirtualTime(clock))
    monkeypatch.setattr('fri.fri_agent.asyncio.sleep', clock.sleep)
    monkeypatch.setattr('fri.fri_agent.REST_SECONDS', REST)  # conftest shortens it; the real wait here.

    async def inline(func, /, *args, **kwargs):  # In the loop, so settle() sees all the work.
        return func(*args, **kwargs)
    monkeypatch.setattr('asyncio.to_thread', inline)
    monkeypatch.setattr('fri.fri_images.load_image', AsyncMock(
        side_effect=lambda url, *args, **kwargs: picture_data(url.rsplit('/', 1)[-1][1:-4])))
    dm = w.fri.get_channel(DM)
    dm.id, dm.recipient = channel, SimpleNamespace(id=member)
    w.fri.get_channel = lambda cid: {1: w.channel, channel: dm}.get(cid)
    key = (channel, member)

    async def fetch(mid):  # A deleted one is gone, as Discord says.
        if mid not in w.rows:
            raise discord.NotFound(SimpleNamespace(status=404, reason='deleted'), 'deleted')
        return w.rows[mid]
    dm.fetch_message = AsyncMock(side_effect=fetch)

    ids, numbers, deleted, replies, bursts, drops, tasks = [], {}, {}, [], {}, [], []
    respond = w.agent.respond

    async def responding(message, *args, **kwargs):
        bursts[message.id] = [event.id for _, event, _ in kwargs.get('burst', ())] or [message.id]
        return await respond(message, *args, **kwargs)
    w.agent.respond = responding
    dropped = w.agent.bursts.dropped

    def dropping(events, reason):
        if events:
            groups = w.agent.bursts.rows.get(key, [])
            if reason == 'message deleted' and not any(row[1] is events[0] for rows in groups for row in rows):
                reason = 'message deleted from its burst'  # Not the whole burst: the rest still answer.
            drops.append({'reason': reason, 'ids': [event.id for event in events], 'seq': next(seq),
                          'taker': [row[1].id for row in groups[-1]] if groups else []})
        return dropped(events, reason)
    w.agent.bursts.dropped = dropping

    events = timeline(order)
    start, span = clock.now, events[-1][0]
    try:
        for at, kind, target in events:
            await clock.advance(start + at)
            if kind == 'D':
                mid = ids[target]
                deleted[target] = next(seq)
                del w.rows[mid]
                w.agent.unsend(channel, [mid])
            else:
                n = len(ids)
                event = w.dm(TEXTS[kind], attachments=[picture(channel, name=f'p{n}.png')] if kind == 'P' else [],
                              user=member, age=span - at)  # Sent in this order, the last one now.
                if event.id <= LAST_ID[0]:  # Never an earlier order's ID, still in sending order.
                    del w.rows[event.id]
                    event.id = LAST_ID[0] + 1
                    w.rows[event.id] = event
                LAST_ID[0] = event.id + 1  # Its reply's (see delivered).
                ids.append(event.id)
                numbers[event.id] = n
                delivered(event)
                deliver = event.reply.side_effect

                async def reply(text, deliver=deliver, event=event, **kwargs):
                    replies.append((event.id, text, next(seq)))
                    return await deliver(text, **kwargs)
                event.reply.side_effect = reply
                tasks.append(asyncio.create_task(w.agent.handle(event)))
            await settle()
        for _ in range(1000):
            if (at := clock.due()) is not None:
                await clock.advance(at)
            elif all(task.done() for task in tasks):
                break
            else:
                await settle()
                assert clock.due() is not None or all(task.done() for task in tasks), 'a handler is stuck'
        else:
            raise AssertionError('the handlers never finished')
        await asyncio.wait_for(settled(w.agent), 10)
        crashes = [repr(task.exception()) for task in tasks if task.exception() is not None]
        return {**record(w, order, key, numbers, deleted, replies, bursts, drops), 'crashes': crashes}
    finally:
        for task in tasks:
            task.cancel()
        await w.fri.close()


def record(w, order, key, numbers, deleted, replies, bursts, drops):
    kinds = [kind for _, kind, _ in order if kind != 'D']
    data = {picture_data(n): n for n, kind in enumerate(kinds) if kind == 'P'}
    by_source = {}
    for body in saves(w):
        by_source.setdefault(int(body['source']['id']), []).append(body)
    answers, notices = [], []
    for mid, text, at in replies:
        if not text.startswith('reply '):
            notices.append((numbers[mid], text))
            continue
        request = w.sent[int(text.split()[1]) - 1]
        seen = [data.get(url, url) for url in pictures_seen(request)]
        saved = by_source.get(mid, [])
        evidence = [numbers[int(row['source']['id'])] for row in saved[0]['burst']] if len(saved) == 1 else None
        if evidence == [] and kinds[numbers[mid]] in 'HW':
            evidence = [numbers[mid]]  # A burst of one carries no burst evidence.
        answers.append({'source': numbers[mid], 'rows': [numbers[i] for i in bursts.get(mid, [mid])],
                        'image': seen[0] if len(seen) == 1 else (tuple(seen) or None), 'seq': at,
                        'worded': evidence, 'saves': len(saved)})
    agent = w.agent
    left = {'bursts': [[numbers.get(row[1].id) for row in rows] for rows in agent.bursts.rows.get(key, [])],
            'pending': key in agent.pending, 'summons': key in agent.summons,
            'handling': [numbers.get(i, i) for i, n in agent.handling.items() if n > 0],
            'turns': [numbers.get(i, i) for i in agent.turns.arrived.get(key[1], ())]}
    return {'kinds': kinds, 'deleted': deleted, 'answers': answers, 'notices': notices,
            'drops': [{'reason': d['reason'], 'rows': [numbers[i] for i in d['ids'] if i in numbers], 'seq': d['seq'],
                       'taker': [numbers[i] for i in d['taker'] if i in numbers]} for d in drops],
            'left': {k: v for k, v in left.items() if v}, 'saves': len(saves(w))}


def real_comparable(result):
    return sorted(((a['source'], tuple(sorted(a['worded'])) if a['worded'] is not None else None, a['image'])
                   for a in result['answers']), key=repr)


@pytest.mark.parametrize('order', RUN, ids=[order_name(order) for order in RUN])
def test_every_order_through_handle(monkeypatch, tmp_path, order):
    main, expected = expect(order, 'main'), expect(order, EXPECT)
    path = os.environ.get('ORDER_RESULTS')
    try:
        real = asyncio.run(run_order(monkeypatch, tmp_path, order))
    except BaseException as exc:
        if path:
            with open(path, 'a') as out:
                out.write(json.dumps({'order': order_name(order), 'expect': EXPECT, 'error': repr(exc),
                                      'match': False}) + '\n')
        raise
    found = broken(real, main)
    match = real_comparable(real) == comparable(expected) and not real['notices'] and not real['crashes']
    if path:
        with open(path, 'a') as out:
            out.write(json.dumps({'order': order_name(order), 'expect': EXPECT, 'real': real_comparable(real),
                                  'expected': comparable(expected), 'notices': real['notices'],
                                  'crashes': real['crashes'], 'drops': real['drops'], 'left': real['left'],
                                  'saves': real['saves'], 'broken': found, 'match': match}) + '\n')
    # Main's own rules aren't the fix's properties (a lone picture gets no answer there); it's held to its answers.
    assert (found if EXPECT == 'fix' else []) == [] and match, (
        f'{order_name(order)}: broken {found}; real {real_comparable(real)} notices {real["notices"]} '
        f'crashes {real["crashes"]}; expected ({EXPECT}) {comparable(expected)}; drops {real["drops"]}; '
        f'left {real["left"]}')


# The round 2 review's cases, with its exact timings, in real time.

def nothing_left_at_all(agent, key=(DM, 20)):
    return (not agent.bursts.rows.get(key) and key not in agent.pending and key not in agent.summons and
            not +agent.handling)


def test_r2_1_a_picture_starting_a_second_burst_leaves_one_answer_to_the_question(monkeypatch, tmp_path):
    question = None

    async def body(w, send):
        nonlocal question
        await send(w.dm('hey'))
        await REAL_SLEEP(5.37)
        await send(w.dm(attachments=[picture(DM)]))
        await REAL_SLEEP(0.21)
        question = w.dm('which button do i click?')
        await send(question)

    async def scenario():
        w, texts, _ = await in_real_time(monkeypatch, tmp_path, body)
        try:
            assert len(texts[question.id]) == 1
            assert [text for said in texts.values() for text in said] == texts[question.id]
            assert [body['source']['id'] for body in saves(w)] == [str(question.id)]
            assert len(w.sent) == 1 and looked_at(w.sent[0]) and nothing_left_at_all(w.agent)
        finally:
            await w.fri.close()
    asyncio.run(scenario())


def test_r2_2_deleting_the_greeting_leaves_the_next_picture_answered(monkeypatch, tmp_path):
    async def body(w, send):
        greeting = w.dm('hey')
        await send(greeting)
        await REAL_SLEEP(0.22)
        await send(w.dm(attachments=[picture(DM, name='older.png')]))
        await REAL_SLEEP(1.97)
        del w.rows[greeting.id]
        w.agent.unsend(DM, [greeting.id])
        await REAL_SLEEP(0.21)
        await send(w.dm(attachments=[picture(DM)]))

    async def scenario():
        w, texts, _ = await in_real_time(monkeypatch, tmp_path, body)
        try:
            assert len([text for said in texts.values() for text in said]) == 1 and len(saves(w)) == 1
            assert len(w.sent) == 1 and looked_at(w.sent[0])  # The newer picture, B.
            assert nothing_left_at_all(w.agent)
        finally:
            await w.fri.close()
    asyncio.run(scenario())
