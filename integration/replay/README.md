# Replay: the offline simulation harness

Drives real Fri turns with no network: the real `Fri.on_message` handlers and the real controller app
(through `TestClient`), a fake Discord (`World`), a scripted provider (`ModelTransport`) and a virtual
clock (`Clock`, pinned to a fixed start so runs are byte-identical). Add new fake capabilities to these
classes in `harness.py`, not beside them. Live mode (`--live-model`) is opt-in and not for development.

## Write a scenario
A `Scenario(name, description, steps, script, checks)` in `scenarios.py`, appended to `SCENARIOS`.

- Steps: `Say(actor, text, channel, label=, reply_to=, canary=)`, `Wait(seconds)`, `FailNextDelivery()`,
  `Deny(channel, actor)`, `Inspect(label, fn)`. Actors and channels are ids from the scenario's tables
  (`names`, `channels`; default `NAMES` and `CHANNELS` in `harness.py`). Use invented names only.
- `script`: provider answers by kind, in order: `reply(...)`, `react(...)`, `quiet()`, `act(...)`, `web(...)`.
  An unscripted call raises `UnscriptedCall`.
- `checks`: `Check(name, fn(replay) -> bool, scripted_only=, known_gap=)`; `replay.step(label)` has the
  route, model calls and deliveries.
- Canary: `Say(..., canary=True)` appends a unique invented token (`replay.canaries[label]`) to the text.

## Run it
From `integration/`: `python -m replay [--scenario NAME] [--report FILE]`. Add `--transcripts DIR` (and
optionally `--fri-sha SHA`) for one transcript per scenario. Tests: `pytest integration/replay`.

## Read a transcript (v1, JSONL)
Line 1 is the header: `transcript`, `scenario`, `fri_sha`, `provider` (`scripted`), `names`, `channels`.
Then one line per step (step 0 is `setup`): `step`, `label`, `t` (virtual seconds), `actor`, `channel`,
`in`, `reply_to`, `route`, `outcome`, `out` (`reply`/`reaction`/`notice`, with `failed`), `stored`,
`model_calls`, `tokens`, `checkpoints` (I/O boundaries crossed, by kind), `checks` (on the last line).
Only labels appear. Mentions become `@name`/`#channel`; the writer raises `TranscriptError` on an actor or
channel missing from the tables, or any number of 15+ digits.

## Checkpoints, steps and the injector
`replay.checkpoint(kind)` runs at each fake boundary: `provider`, `controller`, `discord.send`,
`discord.reaction`, `discord.edit`, `discord.fetch`, `sleep`. A task factory also counts every task
resumption (`send`/`throw`) as a scheduler step; `replay.sched.sequence` is `[(coroutine name, kind)]`,
`replay.sched.kinds` the checkpoint kinds. Timers, future callbacks and async-generator finalizers are not steps.

```python
from replay.harness import Replay
from replay.sched import Injector
base = Replay(scenario, tmp).run()
n = len(base.sched.sequence)                     # count-only run
for k in range(n):                               # rerun with the action before each step
    Replay(scenario, tmp / str(k), injector=Injector(('step', k), lambda r: act(r))).run()
```
`Injector(at=('step', k) | ('checkpoint', k), action)`: `action(replay)` runs once, immediately before
step k resumes (or checkpoint k proceeds). Step 0 is before setup. An async action is driven inline and may
only await things already done. The action's own steps and checkpoints are not counted, so step and checkpoint
numbers before and after it match the count-only run. Its sink writes are recorded. Tasks it creates are the
withdrawal's own queued work: they run as part of the run, counted and recorded, named `injected:<name>`.
An `Injector` that never fires makes `run()` raise.

## The event log and sinks
Every step, checkpoint, sink write and the injection is appended, in order, to one list: `replay.sched.log`.
`replay.sinks()` returns `{sink: [(position, data)]}`, where a position is the item's index in that log.
- `provider`: each model request body as sent.
- `controller`: each controller request (method, path, JSON body), logged before the call runs.
- `discord`: each send, edit and reaction payload, through discord.py's own serializers (files with their
  name and bytes, views as their component payloads, embeds as dicts). Any other object fails the run.
- `rows`: a text dump of the controller DB after each controller call that changed it.
- `files`: Fri's state files (`FRI_DATA` and its config folder), logged before each step and checkpoint
  where they changed.

Capture runs until no task is left on the loop: after the script, Fri closes, remaining tasks get a short
settle, and what is still pending is cancelled and awaited. A final `rows` and `files` snapshot, one past
the last log entry, is a second check on what was retained.

`replay.leaks(canaries, after=None)` returns `[(sink, position)]` for each item holding a canary.
`after='injection'` keeps what was logged after the injection's own entry (`replay.sched.injected_at`).
A number keeps positions greater than it. Canaries must be `canary_token()` values: plain ASCII, so JSON
escaping in a sink can't hide them.

**Providers.** A scripted run answers every backend from the script and never reads a provider credential.
`Scenario(..., claude=True)` makes Claude answer through a stand-in SDK whose requests go through the same
recorder. Otherwise Claude has no key and fails over to the plan, as a fresh controller's default would
without a key. A request with no script row, or a Claude web search, fails the run. Live runs never call Claude.

Use `run(scenario, after=fn)` to read a replay before its temporary directory is removed.

## Known limits
- **Deferred work.** A `leaked` result names the sink and the log position where the canary crossed it, not the task that scheduled the work. Work scheduled before the injection and run after it counts as after the injection.
- **File writes inside one step.** State files are compared before each step and checkpoint. A file written and removed again within one step, with no checkpoint between, is not seen.
- **Transcripts.** The writer checks every field for ID-sized numbers and validates the SHA. It does not look for paths or host names in scenario text: that text is authored and reviewed in the repo like any source.
- **Real timers.** Code that reads `time.monotonic()` or `loop.time()` directly sees real time, not the virtual clock. Only the patched `time.time` and `asyncio.sleep` are virtual. A real-time timeout can therefore make a run nondeterministic; the determinism test is the check.
- **Fake Discord state.** The fake World records edits and deletes as sink bytes but does not yet update the stored message (E-11 adds this).

## Withdrawal simulation (`withdrawal.py`, `liveness.py`)
Proves that a withdrawal injected at any scheduler step or checkpoint of a scripted turn never lets the withdrawn
message's canary reach a sink afterwards. Run against today's code it records the baseline every later step is
compared with; leaks it finds are evidence, not failures.

```
python -m replay.withdrawal --out FILE [--scenario NAME ...] [--kind KIND ...] [--family step|checkpoint|both] [--jobs N]
```
- **Actions** (`ACTIONS`, each `make(label)(replay)`, usable as an `Injector` action): `delete`
  (`Fri.on_raw_message_delete`), `edit` (`on_raw_message_edit`, the world then shows the edited message),
  `forget_me` and `memory_off` (the member says it; both are the one `disable` intent today), `channel`
  (`on_guild_channel_delete`; a permission change withdraws nothing in today's code, so it is no kind) and
  `red_erase` (the controller's `/privacy/erase` with the runtime credential, as Red sends it).
- **Scenarios** (`SIMS`): a `Sim(scenario, label, kinds, skipped)`; the withdrawable message is `Say(..., canary=True)`
  with that label. A kind that cannot apply is left out of `kinds` and named in `skipped`.
- **Enumerator**: `count(sim)` runs the scenario once (plus a final `Settle`, which advances 120 virtual seconds and
  lets 50 steps run so queued withdrawal work drains before the sinks are read); `enumerate_points` reruns it once
  per point from the target's birth (`replay.born[label]`) to the end, per family. A point is `held`, `leaked`
  (what `replay.leaks(canaries, after='injection')` finds in the event log: `provider@pos`, `discord@pos`,
  `controller:<path>@pos`, `rows:<table>`, `files:<path>`; no allowlist; a `rows:` leak is a rows dump taken after
  the injection, so a canary committed and purged again before the run ends still counts) or `crashed` (exception type). `phase` is
  before_provider, model_to_send or after_send. Every scenario runs on the plan and, unless it needs a web
  search, again with `claude=True` (name suffix `_claude`).
- **Mutants** (`MUTANTS`): test-process patches that blind one fence: the Fri take-back probe and the controller's
  pre-delivery check before the first provider request, or after it, and the controller's save refusal. A mutant is
  caught at the points where it turns `held` into `leaked`.
- **Liveness** (`liveness.py`): `hang()` provider rows, `HangNextDelivery`, `Say(wait=False)`, `Pump(steps)` and
  `Inspect` (which may be async). A withdrawal and an unrelated dispatch must finish within `BOUND` steps while
  another turn hangs; two lock mutants must fail one of them.
- **Add a scenario**: append a `Sim` to `SIMS` (a feature that writes member data ships its own, per INTERFACES I-11),
  rerun the CLI with `--summary integration/replay/withdrawal-baseline.json` to refresh the comparison file.
  `test_withdrawal.py` checks a reduced slice against that file.
