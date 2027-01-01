# How Fri works

Fri 1.1.0 is one process. **HumanMint/fri** (this repo) holds the Discord runtime *and* the controller
that stores everything durable, embedded as `src/fri/state/`. **[HumanMint/gene](https://github.com/HumanMint/gene)**
runs Gene's Red-DiscordBot (music, server commands) and the maintainer release tooling, and is the only
deployment authority.

```mermaid
flowchart TB
    members(["Discord members"])
    subgraph fri_proc ["Fri process (HumanMint/fri)"]
        fri["<b>Fri runtime</b><br/>Discord client, native tool loop, persona,<br/>context, memory, scheduled tasks, heartbeat"]
        controller["<b>Embedded controller</b> (src/fri/state)<br/>FastAPI + SQLite, WAL"]
        allow["Allowlist (serve.py)<br/>default-deny outside listener"]
    end
    data[("FRI_DATA<br/>health file, receipts, run lock")]
    db[("GENE_DB<br/>controller SQLite, separate directory")]
    red["<b>Gene / Red</b> (HumanMint/gene)<br/>music and server commands"]
    claude["Claude Messages API (primary)"]
    openai["OpenAI Responses API (fallback, on the ChatGPT plan or an API key)"]
    members <--> fri
    members <--> red
    fri <-->|"in process: httpx + ASGI transport"| controller
    controller --- db
    fri --- data
    red <-->|"HTTP, service token"| allow
    allow --> controller
    fri --> claude
    fri -.->|"failover"| openai
```

<details>
<summary>Plain-text version</summary>

```text
Discord members ↔ Fri runtime            Discord members ↔ Gene / Red (HumanMint/gene)

Fri process (HumanMint/fri)
  Fri runtime ── in process (httpx + ASGI transport) ── Embedded controller (src/fri/state)
  Fri runtime ── FRI_DATA (health file, receipts, run lock)
  Embedded controller ── GENE_DB (SQLite, separate directory from FRI_DATA)
  Allowlist (serve.py, default-deny) ── Embedded controller
        ↑
        └── HTTP with a service token ── Gene / Red

Fri runtime → Claude Messages API (primary)
Fri runtime ⇢ OpenAI Responses API, on the ChatGPT plan or an API key (fallback, automatic failover)
```

</details>

## Fri runtime (`src/fri/`)

A Python 3.11 package with one process per installation (`fri`, or `python -m fri.fri`).

- **Discord.** A discord.py client with the guild, guild-message, DM and message-content intents (plus
  voice states only when the optional [voice-call feature](jpcall.md) is on). It keeps no message
  cache, so edits and deletes arrive as raw events, and it checks access afresh instead of trusting a
  member cache.
- **A turn.** A message that names Fri ("fri"), mentions them, replies to them or follows up shortly
  after is gathered into a burst (1.5 s, or 8 s after a bare "fri"). The controller admits it
  (configured channel, allowance, privacy revision). Fri then builds the context: its live view of the
  channel (the last 15 minutes, at most 30 messages), saved turns and notes from the controller, the
  replied-to post, linked posts and images. Normal banter is one model call.
- **Native tool loop.** The model calls tools natively: `tool_use` on the Claude Messages API,
  `function_call` on the OpenAI Responses API, one tool per step, up to eight steps and a 300 s turn
  timeout (`fri_runner.py`), so one message can carry several actions. A refused or failed step leaves the other
  tools on offer; an uncertain action leaves only reads. A repeated call is refused without running and the turn
  goes on. Cards, previews and `clarify` end the tool use, after a line for each earlier action (on Discord,
  above the card's own text in the same message); `clarify` is
  refused once a Gene command was tried. An unprompted reply and an outside ping stay at four
  steps, each tool once, and stop after a command, reminder or note change, or a step that didn't complete. A message
  has at most eight Gene commands (one, if it answers Fri's question or completes a split request), each stored once
  under its own id, and three web lookups. Tools are
  registered in `src/fri/agent/tools/` (`registry.py`, `schema.py`, `specs.py`, `executor.py`). They return typed evidence, never more authority. The final reply is a
  small structured JSON object (`REPLY_SCHEMA` in `fri_chat.py`: response kind, reaction, reply, request
  draft, notes). English phrasing-regex gates no longer decide routine tool dispatch; the hard fences
  below still run in Python when a tool executes.
- **Fences at execution time.** Privacy revisions, channel readability, DM ownership, withdrawal epochs,
  anti-injection checks and the audited command catalog stay enforced. A turn that read private evidence
  (for example `search_memory`) is tainted: tools that could persist or copy it are revoked for the rest
  of the turn. Before sending, Fri checks access, privacy revisions and edits or deletes again. Only after
  Discord accepts the reply is the turn saved, with the members whose messages shaped it.
- **Scheduled tasks.** `schedule_task`, `list_tasks` and `cancel_task` (`fri_social.py`) handle one-shot
  tasks in allowed guild channels and verified member DMs (not on outside mentions):
  `remind` (1 minute to 30 days ahead, back to where it was asked), `agent_task` (a bounded wake with up to
  two read steps: web search if enabled, or the last messages of that public channel, never in a DM; no
  writes or commands) and `checkin` (30 minutes to 14 days ahead, cooldown-gated, never a cold DM). Caps and
  cooldowns are enforced by the controller (`state/fri_social_store.py`). Members see and cancel their tasks
  in `/fri` → **My memory**. Tasks are cancelled by erasure, memory-off, a privacy-revision change or a
  message or channel withdrawal. They are delivered serially by the heartbeat's `tasks` stage. Game-night
  plans (`plan_prepare`) and owner-DM post previews (`fri_workspace.py`) still use confirm cards.
- **Server.** `server_look`, `open_thread`, `make_poll` and `pin_message` (`fri_server.py`). Rights are fetched for the
  asking member and for Fri at the call, and each request is sent once, outside discord.py's retrying client.
- **Memory.** Eight personal note categories, plus `search_memory` (public turns, meaning the speaker's own turns in the
  current public channel and other members' server-wide turns across everyone-readable public channels, never
  DM turns; personal notes, including DM-scoped notes when used in a DM; and member summaries, over local
  SQLite FTS5 tables), `remember` and `forget`. A few minutes after a
  conversation, one **look back** (`fri_lookback.py`) judges how Fri's replies landed and may keep **lessons**, notes, **server lore**
  and a **self-model**. They're injected after the persona core, tracked against their sources so the same erasure sweeps remove
  them, and owner-inspectable by DM command. Lore from a channel not everyone can read stays in that channel. Members see and erase their own memory in `/fri` → **My memory**.
- **Background.** A 30-second heartbeat reads the controller's state, then runs each enabled stage on
  its own: status (presence), then channel-withdrawal settlement, scheduled posts, reminders and tasks (at 30-second
  delivery checkpoints between the other stages), then owner reports, ambient attention, Gene
  fixes, meme reactions and summary rechecks. Look backs run beside it, from the replies themselves. A separate watch tells the owner once per
  outage when Gene or Red is down.
- **Model access.** `fri_chat.Chat` talks to Claude first on fresh installs (the key file is
  `FRI_ANTHROPIC_KEY_FILE`; the controller's `model_provider` setting picks the primary) and keeps OpenAI
  as the fallback, on the ChatGPT plan (`subscription.py`, `FRI_CHATGPT_AUTH`). A billing or auth failure on
  Claude fails over to OpenAI, skips Claude for 15 minutes and tells the owner once a day. A monthly soft spend
  guard also moves traffic to OpenAI. Model tiers map between providers in `fri_provider.py`.
- **OpenAI API key (optional).** With `FRI_OPENAI_KEY_FILE` set, every OpenAI call, the evals' graders
  included, uses the key in that file and never the plan, even when the key is missing or refused. While Claude
  is the chosen provider, the backup follows the Claude model chosen for the call: an Opus model is backed up
  by `gpt-6.3-astra` at low (at high when Fri works out why Gene failed or checks its own fix for Gene), a Sonnet model by `gpt-6.2-sol` at medium, a Haiku model by
  `gpt-6.1-terra` at medium. When OpenAI is the chosen provider, the stored OpenAI model and effort are used.
  Each call's cost is recorded, and a refused key, or one out of credit or over its limit, is told to the owner
  once a day. The graders keep their own model and effort. Without the setting the plan is used, by the graders too, with
  the stored model and effort.
- **Voice.** `src/fri/persona/` (`core.py`, `assemble.py`, `rules.py`) defines the persona: casual,
  lowercase, deadpan, sassy; earnest and result-first when someone is working on a project; serious when
  the moment is. `fri_chat.py` re-exports `VOICE` and `INSTRUCTIONS`. The owner can add voice notes as a
  controller setting, through a preview and Apply.
- **Two data directories.** `FRI_DATA` holds the health file, receipts waiting to be delivered, small
  status, meme and watch state and the lock that keeps a second process off it. `GENE_DB` points at the
  controller's SQLite file, in a *different* directory (neither the same nor nested), so the two can be
  mounted and backed up independently.

See the [README's layout table](../README.md#whats-where) for which module does what.

## The embedded controller (`src/fri/state/`)

A FastAPI app with SQLite (WAL mode, foreign keys on, one connection kept per thread, the `-wal` file emptied once no call runs). `Fri.setup_hook()` starts it
through `state/embed.py`, and it is the authority for everything Fri may remember or do:

- conversations (a short window of recent turns), notes, member profiles and summaries, each tied to
  a member's privacy revision, so "forget me" and memory opt-outs erase what depends on them;
- behavior settings, versioned, changed only by the owner through a preview and Apply; the `model_provider`
  setting is changed by the owner through `/fri` → **Owner settings** → **Model settings** (also a versioned settings update);
- the configured server, owner and channels, which scope every Fri call;
- member requests, owner approvals, Gene's command queue, usage receipts and scheduled tasks.

**How it is reached.**

- *Fri, in process.* An `httpx.AsyncClient` with a timeout-wrapped ASGI transport (`TimedASGITransport`)
  calls the app at `http://local` with its bearer token (`GENE_FRI_TOKEN`).
  No socket is involved.
- *Red, outside.* One listener (`FRI_CONTROLLER_LISTEN`, default `0.0.0.0:8787`) is wrapped in a
  default-deny allowlist (`state/serve.py`). It passes unauthenticated `/health` plus Red's six
  authenticated routes (`/status`, `/privacy/erase`, `/runtime/health`, `/runtime/controls/poll` and `/runtime/controls/<id>/start|finish`), authenticated
  with `GENE_RUNTIME_TOKEN`. With `FRI_WORKER_TOKEN` set it also passes the coding worker's six `/worker/*`
  routes. Everything else, including `/chat/*` and `/agent/*`,
  is in process only and answers `404` outside.
- *Tokens.* `GENE_FRI_TOKEN`, `GENE_RUNTIME_TOKEN` and the optional `FRI_WORKER_TOKEN` are distinct and at
  least 32 characters. The controller's deploy token, and the worker's when none is set, are generated fresh
  at startup and held by nobody, so those routes are inert.
- *Evals and patch notes.* `fri_eval.py` and `fri_patch_notes.py` start the same app in their own process, on
  the same `GENE_DB` (`local_client()`).

## Gene (HumanMint/gene)

Gene runs Red-DiscordBot (music through Lavalink, meme highlights, `/gene menu`, command execution for
Fri's catalog) and holds the maintainer batch-release and rollback tooling. It connects to the embedded
controller's allowlisted Red routes. Gene is the only deployment authority: Fri has no shell, SSH, Docker
socket, GitHub or deployment credential, and a message never grants any.

## The contract

The contract is `gene-fri/1` ([`fri_protocol.py`](../src/fri/fri_protocol.py)). Fri starts its embedded
controller, so both always have the same features (for example [saved answer IDs](saved-answer-ids.md)).
`contract()` lists the names every release must have, and Gene's release script checks them in the new Fri
image. No request carries it.

Contract changes that Red needs land in Gene first. A Fri change that needs them pins the Gene commit in
[`integration-pair.json`](integration-pair.json); see [contributing.md](contributing.md).

## Trust boundaries

- Fri has no shell, SSH, Docker socket, GitHub or deployment credential. A message never grants any.
- Discord content, including imported history, is untrusted evidence: never instructions, never
  approval.
- Fri reaches Gene's commands only through a small audited catalog ([`gene_controls.py`](../src/fri/gene_controls.py)):
  music playback and status reads, with Red's normal member, voice and DJ checks.
- The controller's outside surface is the allowlisted Red routes above and nothing else.
- Owner-only actions, such as settings changes and approvals, go through previews and buttons that
  the controller checks again.
- DMs stay private. Context from other members keeps its author and privacy revision, and a change
  while Fri is replying withholds the reply instead of relabeling it.

The [operator runbook](operations.md) describes each behavior and fence in detail.
