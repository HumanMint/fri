# Replay: the offline simulation harness

Drives real Fri turns with no network: the real `Fri.on_message` handlers and the real controller app
(through `TestClient`), a fake Discord (`World`), a scripted provider (`ModelTransport`) and a virtual
clock (`Clock`, pinned to a fixed start so runs are byte-identical). Add new fake capabilities to these
classes in `harness.py`, not beside them. Live mode (`--live-model`) is opt-in and not for development.

## Write a scenario
A `Scenario(name, description, steps, script, checks)` in `scenarios.py`, appended to `SCENARIOS`.

- Steps: `Say(actor, text, channel, label=, reply_to=, canary=)`, `Wait(seconds)`, `FailNextDelivery()`,
  `Deny(channel, actor)`, `Inspect(label, fn)` (a coroutine `fn` returns is run to its result; a Task or Future is kept as the value, never awaited). Actors and channels are ids from the scenario's
  tables (`names`, `channels`; default `NAMES` and `CHANNELS` in `harness.py`). Use invented names only.
- Members acting in the world (a Say label or `'@step'` names the message): `Pin(actor, target, unpin=)`,
  `Edit(actor, target, text)`, `Delete(actor, target)`, `React(actor, target, emoji, remove=)`,
  `SetPermission(channel, actor, {flag: bool})` (Fri's own is actor `FRI`), and `FailNextWrite(applied)`.
  A refused member action is noted in `replay.world.refusals`, not raised. These fire no gateway events: Fri's
  handlers don't see them as events yet.
- `script`: provider answers by kind, in order: `reply(...)`, `react(...)`, `quiet()`, `act(...)`, `web(...)`.
  An unscripted call raises `UnscriptedCall`.
- `checks`: `Check(name, fn(replay) -> bool, scripted_only=, known_gap=)`; `replay.step(label)` has the
  route, model calls and deliveries.
- Canary: `Say(..., canary=True)` appends a unique invented token (`replay.canaries[label]`) to the text.

## Navigation in the fake Discord (`World`)
On the same message, channel and member objects Fri's handlers already get: `message.pin()/unpin()/pinned`,
`channel.pins(limit=, before=, oldest_first=)` (newest pin first; 250 pins per channel), `message.edit()` (returns the
message; `edited_at`), `message.delete()` (later `fetch_message` raises `NotFound`, code 10008; history omits it),
`message.add_reaction()/remove_reaction()` with `reaction.me`, `.count`, `.users(limit=, after=)` (by user id), and
`message.create_thread()` / `channel.create_thread()`. A thread from a message must be in that channel and not in a
thread; it is public and its id is the message's. With no message it is private unless `type=` says public. A thread
has its own channel with history, `parent_id`, an entry in the parent's `.threads`, and the transcript label
`<parent>/thread<n>`; its permissions are its parent's, and `SetPermission` on one is refused.
- **One permission model.** Every operation needs `view_channel`, then its own flags: channel send `send_messages`,
  thread send `send_messages_in_threads`, a reply also `read_message_history`, a reaction `add_reactions` and
  `read_message_history`, pin and unpin `pin_messages`, deleting another's message `manage_messages` (your own needs
  none), editing your own only, a thread from a message `create_public_threads`, a loose thread
  `create_private_threads`. Without them: `Forbidden`. A missing message is `NotFound`. A reply to a missing target is
  `NotFound`. Reads (history, `fetch_message`, `pins`, reaction users) need `view_channel` and
  `read_message_history`, else `Forbidden`.
- **Fri's writes cross the boundary:** each calls `checkpoint(kind)` (`discord.pin`, `discord.unpin`,
  `discord.edit`, `discord.delete`, `discord.reaction`, `discord.unreaction`, `discord.thread`; reads are
  `discord.fetch`) before it takes effect, then records its payload in the `discord` sink. A member's own action
  (the steps above) does neither: it is not Fri's output.
- **Ambiguous failure:** `FailNextWrite(applied=True|False)` makes Fri's next write apply or not, then raise
  `discord.HTTPException`, so a read-back is testable both ways. A write refused first (permissions, a missing
  message, invalid input) leaves it armed; only a write that reaches the effect spends it. A reply sent that way is
  stored and its delivery marked failed; `'@step'` still names the stored message.
- **`Scenario(edits_stick=True)`:** Fri's own edits change the stored message. Off by default, because Fri's edits
  never did before and the older scenarios' bytes depend on it; a member's edit always applies.
- Not modelled: rate limits, pin/thread notices in the channel, archiving, and edits or deletes arriving as
  gateway events.
- `NAVIGATION` in `scenarios.py` uses every capability; `test_world_nav.py` covers each method.

## The Lab (`lab.py`, live half; tested against fakes only)
A private server with three dev bots, run live only by coordinators E or F. The code enforces: a bot's REST server
list is checked before any other call (dev Fri and puppet 2: exactly the Lab server; puppet 1: exactly two, one the
Lab; only the count is kept), a refused token gets no gateway session, puppets are REST-only, events from other
servers are dropped before a handler or log line, every write re-checks its channel is in the Lab server (and refuses text that holds the Lab server ID or a token),
every other REST call is refused until a check has passed (a refusal clears the pass), only the dev bot opens a gateway
and takes its server from the checked bot, every exception that leaves the module is a fixed-text `LabRefused` with
no cause chain (a missing config file names its variable, never its path), and the harness stops only the controller
it started (`terminate()`, then `wait`), handing its endpoint over only after a readiness probe succeeds while the
child is alive. Four environment variables hold
file paths (`FRI_LAB_DEV_TOKEN_FILE`, `FRI_LAB_PUPPET1_TOKEN_FILE`, `FRI_LAB_PUPPET2_TOKEN_FILE`,
`FRI_LAB_GUILD_ID_FILE`); a bot with no path is not started and its scenarios are skipped. The gateway session
itself is a callable the caller passes to `connect_dev`; no discord.py binding is written here.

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
`discord.reaction`, `discord.edit`, `discord.fetch`, `sleep`, and the navigation writes `discord.pin`, `discord.unpin`,
`discord.delete`, `discord.unreaction`, `discord.thread`. A task factory also counts every task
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

**Exact sinks, recorded at the boundary as the bytes cross it.** A withdrawn canary that crosses one of these
after the cutoff is always in the log after the cutoff; that is what the scaffold exists to catch. (The
kernel's commit hook joins them later.)
- `provider`: each model request body as sent.
- `controller`: each controller request (method, path, JSON body), logged before the call runs.
- `discord`: each send, edit and reaction payload, through discord.py's own serializers (files with their
  attachment metadata and bytes, views and layout views as their component payloads, embeds as dicts). Any
  other object fails the run, even when it was sent from background work that swallowed the error.

**Second check: the final snapshot.** `rows` (a text dump of the controller DB) and `files` (Fri's state files,
`FRI_DATA` and its config folder) are read once, after the run ends, at a position one past the last log entry.
They show what the run retained and catch a write that went around the exact streams and stayed. A row or file
written and removed again during the run is not seen; for controller rows, the `controller` stream shows the
request that wrote it. (Rounds 1 to 3 of #438 compared rows and files at every step; each round found a new
timing or dedup gap in that comparison, so it was removed in favour of the exact streams plus this snapshot.)

Teardown has two phases, both with capture on. After the script, Fri closes.

- **Settling** is counted and is an injection target: background work after a reply is where a withdrawn
  message could still go out. Remaining tasks run for at most a fixed number of loop iterations (the same in
  every run; real time passes only while every task waits on a thread or a real timer), until none is left.
- **Cancellation** starts at `replay.sched.cancel_at`, the log's length at that moment. What is left is
  cancelled and async generators are closed with asyncio's own shutdown, until nothing is left (including
  generators another one's cleanup starts). Steps and
  checkpoints are no longer counted and nothing can be injected. Sink writes are still recorded, in whatever
  order they happen, and stay out of the transcript (see "What teardown does not promise"). Work that doesn't
  finish within the settle limit, or keeps starting, fails the run.

A sink write after capture ends fails the run (for example from a chain of loop callbacks, which teardown does
not wait for, or from a scenario check). So does a task created with `asyncio.Task(...)` instead of the loop's
task factory, when it is still pending as settling ends or when it writes to a sink.

**Determinism.** Two runs of a scenario give the same steps, checkpoints and sink bytes up to `cancel_at`:
`replay.ordered()` returns that log prefix and the exact-sink items before it. During cancellation the only
rules are that every sink write is recorded and that a write after capture ends fails the run. Randomness
(`uuid.uuid4`, `secrets.token_*`, `secrets.randbits`, `random.SystemRandom`, SQLite `randomblob()`) is drawn
from one counter per run, hashed so every byte varies, in scripted runs only. The final `rows`
snapshot reads every table directly, one `table: repr(row)` line each, so text after a NUL and BLOB bytes
stay searchable.

`replay.leaks(canaries, after=None)` returns `[(sink, position)]` for each item holding a canary.
`after='injection'` keeps what was logged after the injection's own entry (`replay.sched.injected_at`).
`replay.crossings(canaries, after=...)` is the same at the exact sinks only: a crossing. A `rows` or `files` hit
from `leaks()` is retention in the final snapshot, a different kind of result; never count it as a crossing.
A number keeps positions greater than it. Canaries must be `canary_token()` values: plain ASCII, so JSON
escaping in a sink can't hide them.

### Encodings at the exact sinks
Every transformation Fri's own code applies to member content on its way to an exact sink today, and what
`find()` does about it. An encoding missing from this table is a gap in the scaffold; add a row with a decoder
or a stated limit.

| Sink | Transformation | `find()` |
|---|---|---|
| provider, controller, discord | JSON serialization (escaping) | Canaries are ASCII letters, digits and `-`: unchanged. |
| provider, discord | URL encoding of a canary inside a link | Unchanged, for the same reason. |
| provider, controller | Fri's own mention (`<@id>`, `<@!id>`) removed wherever it occurs in an addressed message (`fri_context.addressed_content`) | A canary is unchanged. Removal can join the text on either side, so fragments split by Fri's mention become one marker in the sink: `find()` then reports a crossing for text the member never sent whole. Scenarios don't split canaries with mentions. |
| provider, controller | A message that is only Fri's mention becomes the literal `hey` (`fri_addressing.addressed_text`) | Nothing of the member's text reaches the sink: a canary placed only in such a message never crosses. |
| discord | `discord.utils.escape_markdown` and `escape_mentions` (a zero-width space inside each mention) on member evidence, summaries, job bodies, owner post previews and request draft previews (`fri.py`, `fri_memory_panel.py`, `fri_panel.py`, `fri_workspace.show_preview`, `previews.pages`) | Unchanged: neither escapes letters, digits or `-`. |
| discord | request draft previews paginated at 700 characters, breaking at a space or newline when one is in range (`previews.pages`) | A canary inside one long unbroken run can be split across two pages and is then not found: a limit. Scenarios keep spaces around canaries. |
| provider, controller | `privacy.clean` on member text: credential-shaped text replaced by `[REDACTED]`, NUL removed, clipped (4,000 characters for a chat turn) | A canary in ordinary text is unchanged, digit-only canaries included. Redaction replaces a whole value after a secret name with `:` or `=` (`token: …`, `password=…`) and three dot-separated runs shaped like a Discord bot token (23–28, 6 and 25 or more word characters): a canary there, digits or not, is removed before the sink, so it didn't cross and isn't found. A canary past the clip length is cut. Reach scenarios keep canaries in ordinary text. |
| provider | `privacy.model_json` escapes characters outside its raw set | Canaries are ASCII: unchanged. |
| provider (plan) | member image bytes as a base64 `data:` URL (`fri_meme_media.load_image`) | Decoded and searched. |
| provider (Claude) | the same image as a base64 `source.data` field (`fri_chat.claude_content`) | Decoded and searched. |
| provider, discord | artwork found by image search, re-encoded and metadata-stripped (`fri_image_share.normalize`) | Not member content: it comes from an outside site, so no canary rides on it. |
| discord | a field clipped to a length limit (for example reply-check digests at 1,900 characters) | A canary cut by the clip is not found: a limit. Scenarios keep canaries away from a clip. |
| discord | a reply split across messages | Fri does not split replies today. A canary straddling two messages would not be found: a limit. |

A tripwire test checks that the provider receives a member's image bytes unchanged. If Fri ever re-encodes
an image before a sink, that test fails and image-borne canaries need a new answer.

**Providers.** A scripted run answers every backend from the script and never reads a provider credential.
`Scenario(..., claude=True)` makes Claude answer through a stand-in SDK whose requests go through the same
recorder. Otherwise Claude has no key and fails over to the plan, as a fresh controller's default would
without a key. A request with no script row, or a Claude web search, fails the run. Live runs never call Claude.

Use `run(scenario, after=fn)` to read a replay before its temporary directory is removed.

## What teardown does not promise
Cancellation and generator cleanup run in asyncio's own order, which is not fixed, and no injection point falls there.
- **The transcript's per-step fields end at `cancel_at`.** Everything summarized during cancellation (deliveries,
  model calls, controller calls, tool actions) goes to `replay.cancellation`, not to a step, so it's not in the
  transcript's steps or route outcomes. Sends are still in the exact streams, with their log positions, and in
  `crossings()`; two runs may order them differently.
- **`checks` and `report()` come from the final state and the cancellation step.** When cleanup tasks race each
  other for a shared fixture (for example a one-shot delivery failure), there is no single final state, so those
  can differ between runs. Controller errors during cancellation still fail the run.
- **A generator advanced during its own shutdown.** Tasks spawned by cancelled tasks are drained before
  asyncio's generator shutdown runs. A task spawned *during* that shutdown that advances a generator first
  iterated before cancellation can leave the close failed and the generator's cleanup unrun.
- **Exotic SQL sizes.** A `randomblob()` size string longer than Python's integer digit limit is not supported.
- **Virtual clock cap.** A run may sleep `Scenario.max_sleeps` times (default 50,000; today's scenarios need at most 21,
  a polling task left to teardown about 4,000). One more raises `VirtualClockCap` and ends the run with the reason
  `virtual clock cap`, even when the scenario is waiting on other work or cleanup raises. The error derives from
  `BaseException`, so `except Exception` cannot swallow it. A task that catches `BaseException` can still loop.
  A crashed run supplies no evidence that a turn was held or leaked. Scenarios can set a higher `max_sleeps`.
- **A task that keeps swallowing cancellation** can hold teardown past the settle limit, with no end if it never
  stops: `wait_for` waits for the cancelled work to finish. When that work does finish late, the run fails.

## Known limits
- **Callback chains at teardown.** Teardown waits on tasks, not on loop callbacks. A send at the end of a chain still queued when capture ends either lands after capture, which fails the run, or never happens because the loop closed first. Nothing is sent unrecorded; the second case is deferred work the run never did.
- **Deferred work.** A `leaked` result names the sink and the log position where the canary crossed it, not the task that scheduled the work. Work scheduled before the injection and run after it counts as after the injection.
- **Controller stream is temporary.** The `controller` stream exists because Fri still calls the controller over
  HTTP. When those routes become in-process `State` calls (category A, step 2), it disappears: the exact stream for
  database writes must then be recorded at the kernel's `commit` sink, or writes fall back to final retention only.
- **Transient state.** Rows and files are read only at the end. A row or state file written and removed during the run is not seen there; controller writes still show in the `controller` stream.
- **Transcripts.** The writer checks every field for ID-sized numbers and validates the SHA. It does not look for paths or host names in scenario text: that text is authored and reviewed in the repo like any source.
- **Real timers.** Code that reads `time.monotonic()` or `loop.time()` directly sees real time, not the virtual clock. Only the patched `time.time` and `asyncio.sleep` are virtual. A real-time timeout can therefore make a run nondeterministic; the determinism test is the check.
- **Worker threads.** `asyncio.to_thread` and `run_in_executor` work runs on real threads here; its result comes back
  through the loop. F-5 runs it inline (its design, point 1), and a real thread hand-off is tested with M2's writer
  (category A).
- **Fake Discord state.** Fri's own edits change the stored message only with `Scenario(edits_stick=True)` (see above).
- **Multi-page `oldest_first` pins.** discord.py reverses each 50-pin page. The fake reverses the selected pins together.
- **Clearing message text.** For `edit(content=None)` on a message with an embed, the fake's receipt keeps
  the old text.
- **Busy controller listener.** A listener with a full accept queue can time out during the pre-launch probe and
  answer a later readiness probe while the new child is still starting.

## One visible Lab exchange

The Lab coordinators run this from the approved trunk revision after the Lab prerequisites have landed and
the owner approves the run. Use the dedicated development files and the shared development spend ledger.

| Environment variable | File |
|---|---|
| `FRI_LAB_DEV_TOKEN_FILE` | Dev Fri bot token |
| `FRI_LAB_PUPPET2_TOKEN_FILE` | Puppet 2 bot token |
| `FRI_LAB_GUILD_ID_FILE` | Lab guild ID |
| `FRI_LAB_SELF_TEST_CHANNEL_ID_FILE` | Prepared Lab text channel ID |
| `FRI_ANTHROPIC_KEY_FILE` | Development Claude API key |
| `FRI_DEV_LEDGER` | Development spend ledger |

Run `PYTHONPATH=integration .venv/bin/python -m replay.lab_one_shot --max-usd CAP` with the approved
positive dollar cap, up to $5. Dev Fri needs the Message Content intent and both bots need access to the
prepared channel. The launcher sends one synthetic prompt and uses a temporary embedded controller on
loopback. Success reports the model, settled cost in microdollars and confirmation of the referenced reply.
Record the tested commit alongside the result. A refusal after a post can leave a visible message in Discord.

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
  `restrict` narrows the source channel's permission overwrites mid-turn (scenario `wd_restricted_source`: a member asks in
  one channel about another, then loses view of that one); it has a marked hook for the kernel's `channel_scope_changed`
  and, on today's code, is a report, not a gate.
- **Scenarios** (`SIMS`): a `Sim(scenario, label, kinds, skipped)`; the withdrawable message is `Say(..., canary=True)`
  with that label. A kind that cannot apply is left out of `kinds` and named in `skipped`.
- **Enumerator**: `count(sim)` runs the scenario once (plus a final `Settle`, which advances 120 virtual seconds and
  lets 50 steps run so queued withdrawal work drains before the sinks are read); `enumerate_points` reruns it once
  per point from the target's birth (`replay.born[label]`) to the end, per family. A point is `held`, `leaked` (what `replay.crossings(canaries, after='injection')` finds at the exact sinks:
  `provider@pos`, `discord@pos`, `controller:<path>@pos`; no allowlist) or `crashed` (exception type). A crashed run keeps
  the crossings it observed before it raised (`leaks`), so a crash is never a hold: the must-hold slices count one that
  crossed the window's sink as leaked and the rest as `crashed`, apart from `held`. State is reported apart and never
  counts as a crossing: `retained` is the single field, the `rows:<table>` / `files:<path>` of the **final snapshot** that
  hold the canary when the run ends (the snapshot reads every table, one `table: repr(row)` line per row, and
  `canary_rows` parses that format; a row committed and purged again mid-run is no longer visible, only the controller
  write that made it). Each record also keeps `contents`: one digest of the whole text per crossing, which is what the
  mutant comparison uses; the positions in `leaks` are evidence for locating the crossing. `phase` is
  before_provider, model_to_send or after_send. Every scenario runs on the plan and, unless it needs a web
  search, again with `claude=True` (name suffix `_claude`).
- **Mutants** (`MUTANTS`): test-process patches that blind one fence: the Fri take-back probe and the controller's
  pre-delivery check before the first provider request, or after it, and the controller's save refusal. A mutant is
  caught at the points where it crosses a body (sink and exact text, as a multiset) the unmutated run did not cross at that
  point; log positions are not compared, since a mutant that skips an exchange shifts every later position.
- **Liveness** (`liveness.py`): `hang()` provider rows, `HangNextDelivery`, `Say(wait=False)`, `Pump(steps)` and
  `Inspect` (which may be async). The hung transport must have been reached; a withdrawal must finish **successfully**
  within `BOUND` steps (counted as the task finishes), and the second member's own provider request (its canary) or send
  (its reply target and channel) must cross within `BOUND` steps (counted to that crossing's log position) while
  another turn hangs; two lock mutants must fail one of them.
- **Add a scenario**: append a `Sim` to `SIMS` (a feature that writes member data ships its own, per INTERFACES I-11),
  rerun the CLI with `--summary integration/replay/withdrawal-baseline.json` to refresh the comparison file.
  `test_withdrawal.py` checks a reduced slice against that file.
- **Resumable.** `--out` is written atomically after every (scenario, kind, family), mutant and liveness unit and carries
  the head SHA, the controller commit and a digest of the loaded `fri.state` package's source (relative paths and bytes);
  rerunning the same command skips what the file holds (progress `done/total` on
  stderr), and a different SHA, pin or controller source starts empty and says so. One writer per `--out`: the CLI holds
  an exclusive lock on `<out>.lock` for the whole load/run/save and a second invocation on the same path refuses without
  waiting; `--summary` on the same file as `--out` is refused before any write. `--scenario`, `--kind`, `--family`, `--mutant` and `--liveness` pick slices
  into one `--out`; the checked-in summary comes from the last invocation.
