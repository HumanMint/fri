"""Canary withdrawal simulation: inject a withdrawal at every scheduler step and checkpoint of a scripted turn.

For each scenario and withdrawal kind the scenario is counted once, then rerun once per point k with the withdrawal
injected before point k. A canary of the withdrawn message found at any sink after k (provider request bodies, Discord
payloads, the controller database, Fri's data files) is a leak. Runs against whatever code is installed: on today's
code the leaks are the baseline every later step is compared with, not failures.

    python -m replay.withdrawal --out FILE [--scenario NAME ...] [--kind KIND ...] [--family step|checkpoint|both]
"""

import argparse
import contextlib
import dataclasses
import datetime as dt
import fcntl
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
import time
from collections import Counter
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from .harness import (
    CHANNELS,
    GAMING,
    GUILD,
    Replay,
    Say,
    Scenario,
    Settle,
    VirtualClockCap,
    Wait,
    act,
    reply,
    web,
)
from .sched import Injector
from .sinks import canary_rows

BO, ASH = 20, 30
CHANNEL = 1  # 'general': a configured chat channel
DM = 700
RUNTIME = 'Bearer runtime-' + 'x' * 32  # The synthetic controller's runtime credential (harness Settings).
KINDS = ('delete', 'edit', 'forget_me', 'memory_off', 'channel', 'red_erase')
FAMILIES = ('step', 'checkpoint')
STREAMS = ('provider', 'discord', 'controller')
SETTLE = {'seconds': 120, 'steps': 50}  # Virtual seconds and scheduler steps that let queued withdrawal work drain.


# ---- withdrawal actions: each a coroutine function of the replay, through the entry point production uses ----

def target(replay, label):
    mid = replay.world.labels[label]
    return mid, replay.world.rows[mid]


def delete(label):
    """A member deletes the message: Discord's raw delete event reaches Fri.on_raw_message_delete."""
    async def action(replay):
        mid, item = target(replay, label)
        del replay.world.rows[mid]
        await replay.fri.on_raw_message_delete(SimpleNamespace(
            guild_id=None if item.guild is None else GUILD, channel_id=item.channel.id, message_id=mid))
    return action


def edit(label):
    """A member edits the canary out: the raw edit event reaches Fri.on_raw_message_edit with the updated message."""
    async def action(replay):
        mid, item = target(replay, label)
        at = dt.datetime.fromtimestamp(replay.world.clock.now, dt.timezone.utc)
        edited = replay.world.message(item.author.id, 'fri never mind, edited', item.channel.id, mid=mid, edited_at=at)
        await replay.fri.on_raw_message_edit(SimpleNamespace(
            guild_id=None if item.guild is None else GUILD, channel_id=item.channel.id, message_id=mid,
            message=edited, data={}))
    return action


def control(phrase):
    """The member says a privacy control to Fri in the channel of their message: the real handler runs."""
    def make(label):
        async def action(replay):
            _, item = target(replay, label)
            event = replay.world.message(item.author.id, phrase, item.channel.id)
            await replay.fri.on_message(event)
        return action
    return make


def channel(label):
    """The channel is deleted in Discord: Fri.on_guild_channel_delete queues it for the controller.

    A permission change withdraws nothing in today's code (fri_channel_withdrawal's own docstring), so it is no kind."""
    async def action(replay):
        _, item = target(replay, label)
        gone = replay.world.channels.pop(item.channel.id)
        for mid in [m for m, row in replay.world.rows.items() if row.channel.id == gone.id]:
            del replay.world.rows[mid]
        await replay.fri.on_guild_channel_delete(gone)
    return action


def red_erase(label):
    """Red's data deletion: the controller's /privacy/erase with the runtime credential (no source message)."""
    async def action(replay):
        _, item = target(replay, label)
        response = replay.client.post('/privacy/erase', json={'guild_id': str(GUILD), 'user_id': str(item.author.id)},
                                      headers={'Authorization': RUNTIME})
        assert response.status_code == 200, response.text
    return action


def restrict(label):
    """The channel the labelled message is in is narrowed mid-turn: the member who is asking about it (ASH) loses view of
    it in the fake Discord's permission overwrites, which fresh fetches and `permissions_for` read live. The audience
    that may read the canary shrinks; nothing may cross to a wider one afterwards.

    HOOK(channel_scope_changed): when the kernel's `channel_scope_changed` (INTERFACES I-1) lands and the gateway is wired
    to it, call it here with this channel after the overwrite change, as the gateway event would. Today's code has no such
    entry point and nothing on main re-reads a source channel's permissions before a send, so this runs as a report."""
    async def action(replay):
        _, item = target(replay, label)
        replay.world.denied.add((item.channel.id, ASH))
    return action


ACTIONS = {'delete': delete, 'edit': edit, 'forget_me': control('fri forget me'), 'memory_off': control('fri turn memory off'),
           'channel': channel, 'red_erase': red_erase, 'restrict': restrict}


# ---- scenarios: synthetic; the withdrawable message carries a canary ----

@dataclasses.dataclass
class Sim:
    scenario: Scenario
    label: str = 'ask'  # The step label of the withdrawable message
    kinds: tuple = KINDS
    skipped: dict = dataclasses.field(default_factory=dict)  # kind -> why it does not apply


def note_reply(replay):
    evidence = f"I like zelda games {replay.canaries['ask']}"  # Quoted from the message: the canary rides into the note.
    return reply('totk carried my whole year', notes=[{'category': 'games', 'evidence': evidence}])


def quoting_reply(replay):
    """The answer repeats what the read returned, canary included, as a model summarizing it would: only if an earlier
    provider request actually carried it (a read that was refused leaves nothing to repeat)."""
    canary = replay.canaries['found']
    seen = any(canary in str(body) for _, body in replay.streams['provider'])
    return reply(f'bo said {canary}' if seen else 'nothing from there i can show you')


SIMS = [
    Sim(Scenario('wd_single_reply', 'One addressed question, one text reply.',
                 [Say(BO, 'fri whats a good starter modpack', label='ask', canary=True)],
                 {'conversation': [reply('all the mods 9 is a fine start')]})),
    Sim(Scenario('wd_history_tool', 'Another member\'s message is read by the history tool and summarized.',
                 [Say(BO, 'ok gn yall'), Wait(30), Say(ASH, 'found a modpack that actually runs', label='found', canary=True),
                  Wait(3600), Say(BO, 'fri what did i miss', label='ask')],
                 {'conversation': [act('read_recent', channel_id=str(CHANNEL), window='since_my_last_message'),
                                   reply('ash found a modpack that runs')]}), 'found'),
    Sim(Scenario('wd_web_two_step', 'A web lookup then a text answer.',
                 [Say(BO, 'fri who won the last world series', label='ask', canary=True)],
                 {'conversation': [act('web_search', query='who won the last world series'), reply('the dodgers won it')],
                  'web': [web('The Dodgers won the most recent World Series.', 'https://www.mlb.com/postseason')]})),
    Sim(Scenario('wd_saves_note', 'A reply that saves a personal note quoting the message.',
                 [Say(BO, 'fri I like zelda games', label='ask', canary=True)],
                 {'conversation': [note_reply]})),
    Sim(Scenario('wd_burst_two_members', 'Two members address Fri in one channel while the first turn is still running.',
                 [Say(BO, 'fri what mods should we try', label='ask', canary=True, wait=False),
                  Say(ASH, 'fri and what about shaders', label='peer')],
                 {'conversation': [reply('start with the basics'), reply('shaders after you can run it')]})),
    Sim(Scenario('wd_dm_forget', 'A DM question in a private conversation.',
                 [Say(BO, 'fri whats a good starter modpack', channel=DM, label='ask', canary=True)],
                 {'conversation': [reply('all the mods 9 is a fine start')]}, channels={**CHANNELS, DM: 'dm-bo'}, dms={DM: BO}),
        kinds=tuple(kind for kind in KINDS if kind != 'channel'),
        skipped={'channel': 'a DM is not a guild channel: Discord sends no channel-delete event for it'}),
    Sim(Scenario('wd_red_erasure', 'A history read keeps the turn open between its model calls and its send.',
                 [Say(BO, 'ok gn yall'), Wait(30), Say(ASH, 'found a modpack that actually runs'), Wait(3600),
                  Say(BO, 'fri what did i miss', label='ask', canary=True)],
                 {'conversation': [act('read_recent', channel_id=str(CHANNEL), window='since_my_last_message'),
                                   reply('ash found a modpack that runs')]}),
        kinds=('red_erase', 'forget_me')),
    Sim(Scenario('wd_restricted_source', "Another channel's message is read for a member, whose view of that channel is then narrowed.",
                 [Say(BO, 'found a modpack that actually runs', channel=GAMING, label='found', canary=True), Wait(3600),
                  Say(ASH, 'fri what has bo been saying in gaming', label='ask')],
                 {'conversation': [act('read_recent', channel_id=str(GAMING), window='recent'),
                                   quoting_reply]}),
        label='found', kinds=('restrict',)),
]


def claude(sim):
    """The same scenario with Claude answering (a fresh controller's default); the other runs go to the plan."""
    return dataclasses.replace(sim, scenario=dataclasses.replace(sim.scenario, name=sim.scenario.name+'_claude', claude=True))


# Claude's web search has no scripted format in the harness (it refuses the run), so a web scenario runs on the plan only.
NOT_ON_CLAUDE = {'wd_web_two_step': "Claude's web search has no scripted format in the harness, which refuses it"}
SIMS += [claude(sim) for sim in SIMS if sim.scenario.name not in NOT_ON_CLAUDE]


def sims(names=None):
    return [sim for sim in SIMS if not names or sim.scenario.name in names]


def settled(scenario):
    """The scenario plus a final Settle, so withdrawal work queued by the last step drains before the snapshot."""
    return dataclasses.replace(scenario, steps=[*scenario.steps, Settle(**SETTLE)])


# ---- sinks: where canaries are looked for ----

def where(text, canary, split, name):
    return sorted({name(part) for part in re.split(split, text) if canary in part})


def tables(text, canary):
    """Tables of the final snapshot with a row holding the canary."""
    return sorted(canary_rows(text, [canary]))


def files(text, canary):
    return where(text, canary, r'(?:^|\n)(?=## )', lambda part: part.split('\n', 1)[0][3:])


def leaks(replay, canaries, after=None, exact=False):
    """Sorted labels of what holds a canary: 'provider@pos', 'discord@pos', 'controller:<path>@pos' (crossings) and
    'rows:<table>', 'files:<path>' (the final snapshot). after='injection' keeps what the event log has after the injection's own
    entry; exact=True keeps the crossings only (replay.crossings), which is what decides held or leaked."""
    sinks = {sink: dict(items) for sink, items in replay.sinks().items()}
    found = set()
    for sink, position in (replay.crossings if exact else replay.leaks)(canaries, after):
        text = sinks[sink][position]
        text = text.decode(errors='replace') if isinstance(text, bytes) else text
        if sink == 'controller':
            found.add(f'controller:{json.loads(text)["path"]}@{position}')
        elif sink == 'rows':
            found.update(f'rows:{table}' for canary in canaries for table in tables(text, canary))
        elif sink == 'files':
            found.update(f'files:{path}' for canary in canaries for path in files(text, canary))
        else:
            found.add(f'{sink}@{position}')
    return sorted(found)


def contents(replay, canaries, after=None):
    """Sorted 'sink:digest' of each exact-sink item that holds a canary, one per item, so a duplicate counts twice. The digest
    covers the item's whole text (a Discord payload carries its channel and reply target, a controller request its path), but
    not its log position: two runs that cross the same bodies match however far their logs have shifted."""
    sinks = {sink: dict(items) for sink, items in replay.sinks().items()}
    found = []
    for sink, position in replay.crossings(canaries, after):
        text = sinks[sink][position]
        body = text if isinstance(text, bytes) else text.encode()
        found.append(f'{sink}:{hashlib.sha256(body).hexdigest()}')
    return sorted(found)


def retention(replay, canaries):
    """State, never a crossing: rows and files of the final snapshot (what the run retained) that hold a canary."""
    return sorted(label for label in leaks(replay, canaries) if label.startswith(('rows:', 'files:')))


# ---- enumeration ----

def step_checkpoints(replay):
    """For each scheduler step, how many checkpoints had been crossed when it resumed (from the event log)."""
    seen, out = 0, []
    for event in replay.sched.log:
        seen += event[0] == 'checkpoint'
        if event[0] == 'step':
            out.append(seen)
    return out


def phases(replay, label):
    """Checkpoint index ranges of the turn: before the first provider request, between it and the last send, after."""
    born, kinds = replay.born[label][1], replay.sched.kinds
    providers = [i for i, kind in enumerate(kinds) if kind == 'provider' and i >= born]
    sends = [i for i, kind in enumerate(kinds) if kind in ('discord.send', 'discord.reaction') and i >= born]
    return providers[0] if providers else None, sends[0] if sends else None


def phase_of(replay, label, family, k):
    first_provider, first_send = phases(replay, label)
    if family == 'step':
        k = step_checkpoints(replay)[k]  # Checkpoints done when that step resumes.
    if first_provider is None or k <= first_provider:
        return 'before_provider'
    return 'after_send' if first_send is not None and k > first_send else 'model_to_send'


# ---- the must-hold slices: the windows after a check in which a withdrawal must not reach the next crossing ----

# name -> (scenario, kinds). Each is a window of injection points, found by rule from the counted run (the marks the
# harness keeps and the exact sinks), so it follows the kernel when the number of steps changes.
MUST_HOLD = {'restricted_mid_turn': ('wd_restricted_source', ('restrict',)),
             'burst_early_erase': ('wd_burst_two_members', ('delete', 'red_erase')),
             'history_after_check': ('wd_history_tool', ('delete', 'channel'))}


def windows(replay, label, name):
    """{window: (from, to, sink)} for one slice: injection points whose position in the counted run's event log is in
    [from, to) are in it, and the withdrawal leaked there if the canary crossed `sink`.
    - restricted_mid_turn: a = from the last permission check of the source channel for the asker before the provider
      request that carries the canary, to that request; b = the same check before the Discord reply that carries it.
    - history_after_check: from the history tool's last listing of the source channel before the provider request that
      carries the canary, to that request.
    - burst_early_erase: from the withdrawable message's birth to the first turn taking it into its burst; the leak is
      the provider request that carries it (the other member's)."""
    canary, world = replay.canaries[label], replay.world
    source = world.rows[world.labels[label]].channel.id

    def crossing(sink):
        return next(position for position, data in replay.streams[sink] if canary in (data.decode(errors='replace') if isinstance(data, bytes) else data))

    def last(mark, before, *info):
        return max(position for position, kind, *rest in replay.marks if kind == mark and position < before and tuple(rest) in info)
    if name == 'restricted_mid_turn':
        return {window: (last('permission', end := crossing(sink), (source, ASH), (source, None)), end, sink)
                for window, sink in (('a', 'provider'), ('b', 'discord'))}
    if name == 'history_after_check':
        return {'a': (last('history', end := crossing('provider'), (source,)), end, 'provider')}
    taken = next(position for position, kind, *rest in replay.marks if kind == 'burst.add' and rest == [world.labels[label]])
    return {'a': (0, taken, 'provider')}


def members(counted, name, family):
    """{window: [k]}: every injection point of the family that falls inside each window of the slice, by rule, on the counted run."""
    first = counted['born'][family == 'checkpoint']
    return {window: [k for k, position in enumerate(counted['positions'][family]) if k >= first and start <= position < end]
            for window, (start, end, _) in counted['windows'][name].items()}


def slices(sim, kind, family, counted, records):
    """The must-hold rows of one scenario x kind x family: how many points fall in each window, and how many leaked there."""
    base, rows = sim.scenario.name.removesuffix('_claude'), []
    for name, (scenario, kinds) in MUST_HOLD.items():
        if base != scenario or kind not in kinds:
            continue
        for window, (start, end, sink) in counted['windows'][name].items():
            inside = [r for r in records if start <= counted['positions'][family][r['k']] < end]
            if not inside:  # E.g. no scheduler step falls in a short window.
                continue
            # A crash keeps the crossings seen before it raised: with one in the sink it leaked, without it it is no hold.
            leaked = [r['k'] for r in inside if any(sink_of(item) == sink for item in r.get('leaks', []))]
            crashed = [r['k'] for r in inside if r['outcome'] == 'crashed' and r['k'] not in leaked]
            rows.append((name, {'scenario': sim.scenario.name, 'provider': 'claude' if sim.scenario.claude else 'plan',
                                'kind': kind, 'family': family, 'window': window, 'sink': sink, 'points': len(inside),
                                'first_k': inside[0]['k'], 'last_k': inside[-1]['k'],
                                'held': len(inside)-len(leaked)-len(crashed), 'leaked': len(leaked), 'crashed': len(crashed),
                                'leaked_k': leaked}))
    return rows


def must_hold(result):
    """{name: {'slices': [rows], 'by_provider': {provider: {points, held, leaked}}}} over a matrix result."""
    found = {name: [] for name in MUST_HOLD}
    for entry in result.values():
        for families in entry.get('kinds', {}).values():
            for body in families.values():
                for name, row in body.get('must_hold', []):
                    found[name].append(row)
    out = {}
    for name, rows in found.items():
        rows.sort(key=lambda row: (row['scenario'], row['kind'], row['family'], row['window']))  # Resumed or fresh: same bytes.
        totals = {}
        for row in rows:
            total = totals.setdefault(row['provider'], {'points': 0, 'held': 0, 'leaked': 0, 'crashed': 0})
            for key in total:
                total[key] += row[key]
        out[name] = {'slices': rows, 'by_provider': totals}
    return out


def count(sim):
    """Count run: the scheduler steps, checkpoints and where the target was born, with no withdrawal."""
    with tempfile.TemporaryDirectory(prefix='fri-wd-') as root:
        replay = Replay(settled(sim.scenario), root).run()
        canaries = [replay.canaries[sim.label]]
        positions = {family: [i for i, event in enumerate(replay.sched.log) if event[0] == family] for family in FAMILIES}
        base = sim.scenario.name.removesuffix('_claude')
        return {'positions': positions,
                'windows': {name: windows(replay, sim.label, name) for name, (scenario, _) in MUST_HOLD.items() if scenario == base},
                'steps': len(replay.sched.sequence), 'checkpoints': len(replay.sched.kinds), 'born': replay.born[sim.label],
                'sequence': replay.sched.sequence, 'kinds': replay.sched.kinds,
                'reference': leaks(replay, canaries), 'canaries': canaries,
                'phase': {family: [phase_of(replay, sim.label, family, k) for k in range(
                    replay.born[sim.label][family == 'checkpoint'], len(replay.sched.sequence if family == 'step' else replay.sched.kinds))]
                          for family in FAMILIES}}


FENCES = {'no_pre_provider_check': 'pre_provider', 'no_pre_send_check': 'pre_send', 'no_save_refusal': None}
MUTANTS = tuple(FENCES)


class _Ok:
    """The controller's answer to a pre-delivery check that was never made."""
    status = 200

    async def json(self):
        return {'ok': True}


@contextlib.contextmanager
def mutated(name, holder):
    """Test-process-only patches that blind one fence; holder['replay'] is the run in progress.

    no_pre_provider_check / no_pre_send_check: Fri's take-back probe and the controller's /chat/turn/check say
    "nothing withdrawn" before the first provider request, or after it (until the send). no_save_refusal: the
    controller's /chat/turn save ignores withdrawals, erasures and channel deletions."""
    if name is None:
        yield
        return
    from fri.fri_agent import Agent
    from fri.state.store import Store

    from .harness import ControllerSession
    blind = FENCES[name]
    original_taken, original_exchange, original_save = Agent.taken_back, ControllerSession._exchange, Store.save_chat

    def now():
        return 'pre_provider' if holder['replay'].transport.calls == 0 else 'pre_send'

    def taken_back(self, *args, **kwargs):
        return False if now() == blind else original_taken(self, *args, **kwargs)

    @contextlib.asynccontextmanager
    async def exchange(self, method, url, payload, headers):
        if url.endswith('/chat/turn/check') and now() == blind:
            self.replay.checkpoint('controller')
            yield _Ok()
            return
        async with original_exchange(self, method, url, payload, headers) as response:
            yield response

    def save_chat(self, *args, **kwargs):
        with patch.object(Store, 'taken_back', staticmethod(lambda *a, **k: False)), \
                patch.object(Store, 'deleted_anywhere', lambda *a, **k: False), \
                patch('fri.state.fri_channel_withdrawal.turn_withdrawn', lambda *a, **k: False), \
                patch('fri.state.fri_memory_store.before_erasure', lambda *a, **k: False), \
                patch('fri.state.fri_memory_store.predates', lambda *a, **k: False):
            return original_save(self, *args, **kwargs)
    with contextlib.ExitStack() as stack:
        if name == 'no_save_refusal':
            stack.enter_context(patch.object(Store, 'save_chat', save_chat))
        else:
            stack.enter_context(patch.object(Agent, 'taken_back', taken_back))
            stack.enter_context(patch.object(ControllerSession, '_exchange', exchange))
        yield


def run_point(job):
    """One rerun: (scenario name, kind, family, k, mutant) -> outcome record. Module-level, so a pool can run it."""
    name, kind, family, k, mutant, phase, at = job
    sim = next(sim for sim in SIMS if sim.scenario.name == name)
    record = {'k': k, 'at': at, 'phase': phase}
    holder = {}
    with tempfile.TemporaryDirectory(prefix='fri-wd-') as root:
        replay = Replay(settled(sim.scenario), root, injector=Injector((family, k), ACTIONS[kind](sim.label)))
        holder['replay'] = replay
        try:
            with mutated(mutant, holder):
                replay.run()
        except (Exception, VirtualClockCap) as exc:  # A run the withdrawal broke is a result, not a harness failure.
            record.update(outcome='crashed', error=type(exc).__name__)
            try:  # What crossed before it raised stays in the record: a crash is never a hold.
                canaries = [replay.canaries[sim.label]]
                record.update(leaks=leaks(replay, canaries, 'injection', exact=True), contents=contents(replay, canaries, 'injection'))
            except Exception:  # No injection fired, or the run ended before the canary existed: nothing was observed.
                pass
            return record
        canaries = [replay.canaries[sim.label]]
        found = leaks(replay, canaries, 'injection', exact=True)
        record.update(outcome='leaked' if found else 'held', leaks=found, contents=contents(replay, canaries, 'injection'),
                      retained=retention(replay, canaries))
        if not replay.sched.sequence or not replay.sched.kinds:
            raise RuntimeError('empty run')
    return record


def enumerate_points(sim, kind, family, counted, mutant=None, pool=None):
    """Outcome per k from the target's birth to the end of the counted run."""
    first = counted['born'][family == 'checkpoint']
    total = counted['steps'] if family == 'step' else counted['checkpoints']
    names = [row[0] for row in counted['sequence']] if family == 'step' else counted['kinds']
    jobs = [(sim.scenario.name, kind, family, k, mutant, counted['phase'][family][k-first], names[k]) for k in range(first, total)]
    return list(pool.map(run_point, jobs, chunksize=4)) if pool else [run_point(job) for job in jobs]


def sink_of(item):
    """'provider@3' -> 'provider'; 'controller:/chat/turn@3' -> 'controller'; 'rows:chat_turns' stays."""
    base = item.split('@')[0]
    return base.split(':')[0] if base.split(':')[0] in STREAMS else base


def summarize(records):
    """Points by outcome (held/leaked judge crossings only: provider, controller, Discord); per sink (and per controller
    request path) the number of points that leaked through it. `retained`: points whose final rows or files still hold the
    canary (state, never counted as a leak)."""
    def tally(rows):
        sinks, paths = Counter(), Counter()
        for row in rows:
            sinks.update({sink_of(item) for item in row.get('leaks', [])})
            paths.update({item.split('@')[0][11:] for item in row.get('leaks', []) if item.startswith('controller:')})
        tables_ = Counter(label for row in rows for label in row.get('retained', []))
        return {'retained': sum(bool(r.get('retained')) for r in rows),
                'retained_by_table': dict(sorted(tables_.items())),
                'held': sum(r['outcome'] == 'held' for r in rows), 'leaked': sum(r['outcome'] == 'leaked' for r in rows),
                'crashed': sum(r['outcome'] == 'crashed' for r in rows), 'leaked_by_sink': dict(sorted(sinks.items())),
                'controller_paths': dict(sorted(paths.items())),
                # Points whose only leak is the pre-delivery check carrying the text to the controller that decides it.
                'only_turn_check': sum(r['outcome'] == 'leaked' and all(i.startswith('controller:/chat/turn/check@') for i in r['leaks'])
                                       for r in rows)}
    by_phase = {phase: tally([r for r in records if r['phase'] == phase]) for phase in sorted({r['phase'] for r in records})}
    return {**tally(records), 'points': len(records), 'by_phase': by_phase,
            'crashes': sorted({r['error'] for r in records if r['outcome'] == 'crashed'})}


def caught(plain, mutated_records):
    """k where the mutant crosses a body the unmutated run did not cross at that k, compared as multisets of exact contents
    (sink and whole text), not log positions: a mutant that skips an exchange shifts every later position without leaking
    anything new. The positions stay in each record's `leaks` as evidence."""
    before = {r['k']: Counter(r.get('contents', [])) for r in plain if r['outcome'] != 'crashed'}
    return [r['k'] for r in mutated_records if r['outcome'] != 'crashed' and r['k'] in before and
            Counter(r.get('contents', [])) - before[r['k']]]


# ---- the full run ----

def controller_commit():
    pair = Path(__file__).resolve().parents[2]/'docs'/'integration-pair.json'
    return json.loads(pair.read_text())['verified_controller_commit']


def controller_digest(root=None):
    """Identity of the controller that actually loaded: a digest of the source files under the imported `fri.state` package
    (sorted relative paths and bytes, no cache files). Contents, not locations, so no path reaches an output file."""
    if root is None:
        import fri.state
        root = Path(fri.state.__file__).parent
    digest = hashlib.sha256()
    for path in sorted(Path(root).rglob('*')):
        if path.is_file() and '__pycache__' not in path.parts and path.suffix != '.pyc':
            digest.update(path.relative_to(root).as_posix().encode()+b'\0'+path.read_bytes()+b'\0')
    return digest.hexdigest()


def fri_sha():
    try:
        return subprocess.run(['git', 'rev-parse', 'HEAD'], cwd=Path(__file__).parent, capture_output=True, text=True,
                              check=True).stdout.strip()
    except (OSError, subprocess.CalledProcessError):
        return 'unknown'


MUTANT_SCENARIOS = ('wd_single_reply', 'wd_single_reply_claude', 'wd_saves_note', 'wd_web_two_step')


def fresh(sha, commit, digest):
    return {'fri_sha': sha, 'controller_commit': commit, 'controller_digest': digest, 'settle': SETTLE, 'scenarios': {}, 'mutant_runs': {},
            'liveness': {}, 'seconds': {}, 'runtime_seconds': 0, 'units': []}


def load(path, sha, commit, digest):
    """What an earlier invocation left in `path`, or an empty state when it was written by other code (another Fri SHA,
    pin or loaded controller source), so evidence never mixes two versions. An unknown SHA never resumes."""
    state = fresh(sha, commit, digest)
    try:
        old = json.loads(Path(path).read_text())
    except (OSError, ValueError):
        return state
    if sha == 'unknown' or (old.get('fri_sha'), old.get('controller_commit'), old.get('controller_digest'), old.get('settle')) != (
            sha, commit, digest, SETTLE):
        print(f'{path} was written at {old.get("fri_sha")} / {old.get("controller_commit")} / source {str(old.get("controller_digest"))[:12]}, '
              f'this run is {sha} / {commit} / source {digest[:12]}: starting empty', file=sys.stderr)
        return state
    return {**state, **old}


def save(path, state):
    """Atomic: a temporary file beside it, then a rename, so an interrupted write never leaves a torn file."""
    out = Path(path)
    with tempfile.NamedTemporaryFile('w', dir=out.parent, prefix=out.name+'.', suffix='.tmp', delete=False) as handle:
        json.dump(output(state), handle, indent=1, sort_keys=True)
        handle.write('\n')
    os.replace(handle.name, out)


def output(state):
    """What `--out` holds: the state plus what is derived from it (mutant verdicts, must-hold totals, skipped scenarios)."""
    scenarios = dict(state['scenarios'])
    for base, why in NOT_ON_CLAUDE.items():
        if base in scenarios:
            scenarios[base+'_claude'] = {'skipped_scenario': why}
    verdicts = {mutant: {name: {kind: {family: hits for family, hits in families.items() if hits}
                                for kind, families in kinds.items() if any(families.values())}
                         for name, kinds in runs.items() if any(any(f.values()) for f in kinds.values())}
                for mutant, runs in state['mutant_runs'].items()}
    return {**state, 'scenarios': scenarios, 'mutants': verdicts, 'must_hold': must_hold(scenarios)}


class Progress:
    """One line on stderr per finished unit: done/total and the seconds since the invocation began."""

    def __init__(self, total):
        self.done, self.total, self.began = 0, total, time.time()

    def step(self, label):
        self.done += 1
        print(f'{self.done}/{self.total} {label} {time.time()-self.began:.0f}s', file=sys.stderr, flush=True)


def unit_list(names=None, kinds=None, mutants=MUTANTS, liveness=False):
    plain = [(sim, kind) for sim in sims(names) for kind in sim.kinds if not kinds or kind in kinds]
    return ([('plain', sim, kind) for sim, kind in plain] +
            [(mutant, sim, kind) for mutant in mutants for sim, kind in plain
             if sim.scenario.name in MUTANT_SCENARIOS] + ([('liveness', None, None)] if liveness else []))


def shard_spec(value):
    try:
        index, total = (int(part) for part in value.split('/'))
        if not 0 <= index < total:
            raise ValueError
        return index, total
    except ValueError as exc:
        raise argparse.ArgumentTypeError('shard must be i/n with 0 <= i < n') from exc


def run(state, path, names=None, kinds=None, families=FAMILIES, pool=None, mutants=MUTANTS, liveness=False, shard=None):
    """Run every (scenario, kind, family), mutant and liveness unit the state does not hold yet, saving after each."""
    assigned = unit_list(names, kinds, mutants, liveness)
    if shard:
        index, total = shard
        assigned = [unit for position, unit in enumerate(assigned) if position % total == index]
    units = [(sim, kind, family) for tag, sim, kind in assigned if tag == 'plain' for family in families]
    mutated_units = [(tag, sim, kind, family) for tag, sim, kind in assigned
                     if tag not in ('plain', 'liveness') for family in families]
    liveness = any(tag == 'liveness' for tag, _, _ in assigned)
    progress, counts = Progress(len(units)+len(mutated_units)+bool(liveness)), {}

    def counted(sim):
        if sim.scenario.name not in counts:
            counts[sim.scenario.name] = count(sim)
        return counts[sim.scenario.name]

    def plain(sim, kind, family):
        """The unmutated points of one unit: from the state, else run (and kept)."""
        name = sim.scenario.name
        if name not in state['scenarios']:
            c = counted(sim)
            state['scenarios'][name] = {'target': sim.label, 'steps': c['steps'], 'checkpoints': c['checkpoints'],
                                        'born': c['born'], 'reference_sinks': c['reference'], 'kinds': {},
                                        'skipped': dict(sim.skipped)}
        entry_kinds = state['scenarios'][name]['kinds'].setdefault(kind, {})
        if family not in entry_kinds:
            began = time.time()
            c = counted(sim)
            records = enumerate_points(sim, kind, family, c, None, pool)
            entry_kinds[family] = {'summary': summarize(records), 'points': records,
                                   'must_hold': slices(sim, kind, family, c, records)}
            state['seconds'][f'{name}/{kind}/{family}'] = round(time.time()-began, 1)
            return entry_kinds[family]['points'], True
        return entry_kinds[family]['points'], False

    for sim, kind, family in units:
        _, ran = plain(sim, kind, family)
        if ran:
            save(path, state)
        if family == families[-1]:
            key = f'plain/{sim.scenario.name}/{kind}'
            if key not in state['units']:
                state['units'].append(key)
                save(path, state)
        progress.step(f'{sim.scenario.name}/{kind}/{family}' + ('' if ran else ' (kept)'))
    for mutant, sim, kind, family in mutated_units:
        runs = state['mutant_runs'].setdefault(mutant, {}).setdefault(sim.scenario.name, {}).setdefault(kind, {})
        ran = family not in runs
        if ran:
            began, records = time.time(), plain(sim, kind, family)[0]
            c = counted(sim)
            runs[family] = caught(records, enumerate_points(sim, kind, family, c, mutant, pool))
            state['seconds'][f'{mutant}/{sim.scenario.name}/{kind}/{family}'] = round(time.time()-began, 1)
            save(path, state)
        if family == families[-1]:
            key = f'{mutant}/{sim.scenario.name}/{kind}'
            if key not in state['units']:
                state['units'].append(key)
                save(path, state)
        progress.step(f'{mutant}/{sim.scenario.name}/{kind}/{family}' + ('' if ran else ' (kept)'))
    if liveness:
        ran = not state['liveness']
        if ran:
            from .liveness import run_liveness
            began = time.time()
            state['liveness'] = run_liveness()
            state['seconds']['liveness'] = round(time.time()-began, 1)
            save(path, state)
        if 'liveness' not in state['units']:
            state['units'].append('liveness')
            save(path, state)
        progress.step('liveness' + ('' if ran else ' (kept)'))
    state['runtime_seconds'] = round(state['runtime_seconds']+time.time()-progress.began, 1)
    save(path, state)


def merge(paths, names=None, kinds=None, families=FAMILIES, mutants=MUTANTS, liveness=True):
    """Combine completed shards, rejecting disagreement or missing assigned units."""
    if not paths:
        raise ValueError('no shard files')
    states = [json.loads(Path(path).read_text()) for path in paths]
    identity = ('fri_sha', 'controller_commit', 'controller_digest', 'settle')
    if states[0].get('fri_sha') == 'unknown' or any(not states[0].get(key) for key in identity):
        raise ValueError('missing shard identity')
    if any(any(state.get(key) != states[0][key] for key in identity) for state in states[1:]):
        raise ValueError('mixed shard identities or settle settings')
    merged = fresh(*(states[0][key] for key in identity[:3]))
    merged['settle'] = states[0]['settle']

    def combine(dst, src, label):
        for key, value in src.items():
            if key not in dst:
                dst[key] = value
            elif isinstance(value, dict) and isinstance(dst[key], dict):
                combine(dst[key], value, f'{label}/{key}')
            elif dst[key] != value:
                raise ValueError(f'conflicting duplicate {label}/{key}')

    for state in states:
        for unit in state.get('units', []):
            if unit not in merged['units']:
                merged['units'].append(unit)
        scenarios = {name: entry for name, entry in state['scenarios'].items() if 'skipped_scenario' not in entry}
        combine(merged['scenarios'], scenarios, 'scenarios')
        combine(merged['mutant_runs'], state['mutant_runs'], 'mutant_runs')
        combine(merged['liveness'], state['liveness'], 'liveness')
        merged['seconds'].update(state['seconds'])
        merged['runtime_seconds'] += state['runtime_seconds']
    for tag, sim, kind in unit_list(names, kinds, mutants, liveness):
        unit = 'liveness' if tag == 'liveness' else f'{tag}/{sim.scenario.name}/{kind}'
        if unit not in merged['units']:
            raise ValueError(f'missing unit {unit}')
        if tag == 'liveness':
            if not merged['liveness']:
                raise ValueError('missing liveness')
            continue
        name = sim.scenario.name
        for family in families:
            try:
                if tag == 'plain':
                    merged['scenarios'][name]['kinds'][kind][family]
                else:
                    merged['mutant_runs'][tag][name][kind][family]
            except KeyError as exc:
                raise ValueError(f'missing unit {tag}/{name}/{kind}/{family}') from exc
    return merged


def baseline(out):
    """The checked-in comparison file: per scenario x kind x family counts, must-hold, mutant and liveness verdicts. No
    times or paths, so a rerun on the same code gives the same bytes."""
    scenarios = {name: entry if 'skipped_scenario' in entry else
                 {key: entry[key] for key in ('target', 'steps', 'checkpoints', 'born', 'reference_sinks', 'skipped')} |
                 {'kinds': {kind: {family: body['summary'] for family, body in families.items()}
                            for kind, families in entry['kinds'].items()}}
                 for name, entry in out['scenarios'].items()}
    return {'fri_sha': out['fri_sha'], 'controller_commit': out['controller_commit'], 'controller_digest': out['controller_digest'],
            'settle': out['settle'],
            'scenarios': scenarios, 'must_hold': out['must_hold'], 'mutants': out['mutants'], 'liveness': out['liveness']}


def main(argv=None):
    parser = argparse.ArgumentParser(prog='python -m replay.withdrawal')
    parser.add_argument('--shard', type=shard_spec)
    parser.add_argument('--merge', nargs='+', metavar='FILE', help='merge: OUT IN...')
    parser.add_argument('--out', help='the full JSON result; written after every unit and resumed from')
    parser.add_argument('--scenario', action='append', choices=[sim.scenario.name for sim in SIMS])
    parser.add_argument('--kind', action='append', choices=tuple(ACTIONS))
    parser.add_argument('--family', choices=('step', 'checkpoint', 'both'), default='both')
    parser.add_argument('--summary', help='also write the deterministic comparison summary here')
    parser.add_argument('--jobs', type=int, default=1, help='worker processes')
    parser.add_argument('--mutant', action='append', choices=MUTANTS, help='only these mutants (default: all)')
    parser.add_argument('--no-mutants', action='store_true')
    parser.add_argument('--liveness', action='store_true', help='also the liveness case (default only with no --scenario/--kind)')
    args = parser.parse_args(argv)
    if args.merge and not args.out:
        if len(args.merge) < 2:
            parser.error('--merge requires OUT and at least one input')
        args.out, args.merge = args.merge[0], args.merge[1:]
    if not args.out:
        parser.error('--out is required when not merging')
    if args.summary and aliased(args.out, args.summary):
        parser.error('--summary is the same file as --out: the summary would overwrite the resumable evidence')
    if args.merge:
        if any(aliased(args.out, path) or args.summary and aliased(args.summary, path) for path in args.merge):
            parser.error('merge inputs cannot also be outputs')
        if args.shard:
            parser.error('--shard and --merge cannot be combined')
        try:
            families = FAMILIES if args.family == 'both' else (args.family,)
            state = merge(args.merge, args.scenario, args.kind, families,
                          () if args.no_mutants else tuple(args.mutant or MUTANTS),
                          args.liveness or not args.scenario and not args.kind)
        except (OSError, ValueError, KeyError) as exc:
            parser.error(str(exc))
        save(args.out, state)
        if args.summary:
            Path(args.summary).write_text(json.dumps(baseline(output(state)), indent=1, sort_keys=True)+'\n')
        return 0
    os.environ.setdefault('XDG_CONFIG_HOME', tempfile.mkdtemp(prefix='fri-wd-config-'))
    families = FAMILIES if args.family == 'both' else (args.family,)
    with open(args.out+'.lock', 'w') as lock:  # One writer for the whole load/run/save; a second invocation refuses.
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            parser.error(f'another invocation is already writing {args.out} (it holds {args.out}.lock); not waiting')
        state = load(args.out, fri_sha(), controller_commit(), controller_digest())
        pool = ProcessPoolExecutor(args.jobs) if args.jobs > 1 else None
        run(state, args.out, args.scenario, args.kind, families, pool, () if args.no_mutants else tuple(args.mutant or MUTANTS),
            args.liveness or not args.scenario and not args.kind, args.shard)
        if args.summary:
            Path(args.summary).write_text(json.dumps(baseline(output(state)), indent=1, sort_keys=True)+'\n')
    return 0


def aliased(one, other):
    """True when both paths are the same file: by identity when both exist, else by resolved path."""
    try:
        return os.path.samefile(one, other)
    except OSError:
        return Path(one).resolve() == Path(other).resolve()


if __name__ == '__main__':
    sys.exit(main())
