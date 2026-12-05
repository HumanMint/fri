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
