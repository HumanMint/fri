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
only await things already done. Nothing the action does is counted or recorded.

## Sinks and leaks
`replay.sinks()` returns `{sink: [(position, data)]}`; position = scheduler steps resumed so far.
`provider`: each request body as sent. `discord`: each send, edit and reaction payload (JSON text).
`rows`: a text dump of the controller DB. `files`: the text of files under `FRI_DATA`. `rows` and `files`
are snapshots taken when called (and at the end of the run). `replay.leaks(canaries, after=None)` returns
`[(sink, position)]` for each item holding a canary; `after=k` keeps positions > k, which is every step
from step k on when an injector fired before step k. Use `run(scenario, after=fn)` to read a replay
before its temporary directory is removed.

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
  (`provider@pos`/`discord@pos` after the point; `rows:<table>`, `files:<path>` in the final state, no allowlist) or
  `crashed` (exception type). `phase` is before_provider, model_to_send or after_send.
- **Mutants** (`MUTANTS`): test-process patches that blind one fence: the Fri take-back probe and the controller's
  pre-delivery check before the first provider request, or after it, and the controller's save refusal. A mutant is
  caught at the points where it turns `held` into `leaked`.
- **Liveness** (`liveness.py`): `hang()` provider rows, `HangNextDelivery`, `Say(wait=False)`, `Pump(steps)` and
  `Inspect` (which may be async). A withdrawal and an unrelated dispatch must finish within `BOUND` steps while
  another turn hangs; two lock mutants must fail one of them.
- **Add a scenario**: append a `Sim` to `SIMS` (a feature that writes member data ships its own, per INTERFACES I-11),
  rerun the CLI with `--summary integration/replay/withdrawal-baseline.json` to refresh the comparison file.
  `test_withdrawal.py` checks a reduced slice against that file.
