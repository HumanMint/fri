# Fri

Fri is a Discord companion bot: a deadpan, slightly sassy regular in your server who turns earnest and
useful when someone's working on something. Fri uses they/them. They answer when named, mentioned or
replied to, read the room (recent history, images, replies, threads, pins, links), react now and then,
keep small notes members can see and erase, look things up, schedule one-shot reminders and check-ins,
and hand music and server commands to [Gene](https://github.com/HumanMint/gene).

This repository is Fri's runtime, version **1.1.0**. Since 1.1.0 it also carries the controller that stores
everything that has to last (conversations, memory, privacy, settings, approvals, scheduled tasks): a
FastAPI + SQLite app in `src/fri/state/` that runs **inside the Fri process**. Fri calls it in process;
Gene's Red bot reaches only a small slice of it over one outside listener: unauthenticated `/health` plus a few authenticated routes.

```mermaid
flowchart TB
    members(["Discord members"])
    subgraph fri_proc ["Fri process (this repo)"]
        fri["<b>Fri runtime</b><br/>Discord client, native tool loop, persona,<br/>context, memory, scheduled tasks, heartbeat"]
        controller["<b>Embedded controller</b> (src/fri/state)<br/>FastAPI + SQLite: conversations, memory,<br/>privacy, settings, requests, tasks"]
    end
    red["<b>Gene / Red</b> (HumanMint/gene)<br/>music and server commands"]
    claude["Claude Messages API<br/>(primary)"]
    openai["OpenAI Responses API<br/>(fallback, on the ChatGPT plan or an API key)"]
    members <--> fri
    members <--> red
    fri <-->|"in process, contract gene-fri/1"| controller
    red <-->|"allowlisted Red routes only"| controller
    fri --> claude
    fri -.->|"failover"| openai
```

<details>
<summary>Plain-text version</summary>

```text
Discord members
      ↕
Fri process (this repo)
  ├─ Fri runtime: Discord client, native tool loop, persona, context, memory, scheduled tasks, heartbeat
  │        ↕  in process, contract gene-fri/1
  └─ Embedded controller (src/fri/state): FastAPI + SQLite
           ↕  one outside listener, allowlisted Red routes only
Gene / Red (HumanMint/gene): music and server commands, also talks to Discord members

Fri → Claude Messages API (primary)
Fri → OpenAI Responses API, on the ChatGPT plan or an API key (fallback, automatic failover)
```

</details>

**Try it in your own server:** [docs/quickstart.md](docs/quickstart.md) walks through running Fri and its
embedded controller against a test server you own.

## Quickstart

You need `git`, [`uv`](https://docs.astral.sh/uv/getting-started/installation/), a Discord bot
application for Fri, a test server, and model access: an Anthropic API key, a ChatGPT plan that can sign
Fri in or an OpenAI API key, or one of each ([details](docs/quickstart.md#what-you-need)). Follow the quickstart to create a private
`.env.local` with your test server settings, then:

```sh
git clone https://github.com/HumanMint/fri.git && cd fri
uv sync --frozen
# Option A, the default on a fresh install: put your Anthropic API key in .secrets/anthropic-key (mode 0600)
# Option B: sign in with ChatGPT
uv run --no-sync python scripts/connect_chatgpt.py
uv run --no-sync --env-file .env.local fri
```

`.env.local`, `.state/` and `.secrets/` are git-ignored. A fresh controller starts with Fri switched
off; [step 6](docs/quickstart.md#6-say-hi) shows how to turn them on.

## How it fits together

- **Fri runtime** (`src/fri/`, Python 3.11, discord.py): the Discord client, model calls, Fri's voice
  (`src/fri/persona/`), context gathering, a native model tool loop (`src/fri/agent/tools/`), friend-grade
  memory, one-shot scheduled tasks and background attention.
- **Embedded controller** (`src/fri/state/`, FastAPI + SQLite in WAL mode): stores conversations, notes
  and memory, enforces privacy, scope and allowances, and owns settings, member requests, owner approvals
  and scheduled tasks. `GENE_DB` points at its database and must sit in a different directory from
  `FRI_DATA`. Fri calls it in process over `httpx` with an ASGI transport. Its one outside listener
  (`FRI_CONTROLLER_LISTEN`) is default-deny and serves only unauthenticated `/health` and the authenticated
  routes Gene's Red bot needs; every other route answers `404` from outside. Fri, the evals
  and the patch-notes tool all need `GENE_DB`.
- **Models.** Claude (Messages API, key file from `FRI_ANTHROPIC_KEY_FILE`) is the default on a fresh
  install. OpenAI's Responses API is the fallback, on the ChatGPT plan (Sign in with ChatGPT) or, with
  `FRI_OPENAI_KEY_FILE` set, on an API key; installs that ran on OpenAI before keep it as their chosen
  provider. A billing or auth failure on Claude fails over automatically.
- **Gene / Red** ([HumanMint/gene](https://github.com/HumanMint/gene)): Red-DiscordBot cogs for music and
  server commands, plus the maintainer batch-release and rollback tooling. Fri queues music and status
  commands for it through the audited command catalog; Red's member, voice and DJ checks still apply. Gene
  is the only deployment authority: Fri has no shell, SSH, Docker, GitHub or deployment credentials.
- **The contract.** `gene-fri/1` names what every release must have; Gene's release script checks it.

[docs/architecture.md](docs/architecture.md) follows a message through the system and lists the trust
boundaries.

## What's where

| Path | What it holds |
| --- | --- |
| `src/fri/fri.py` | Entry point (`fri`), the Discord client, the embedded controller's startup, `/fri`, the health file |
| `src/fri/state/` | The embedded controller: store, API routes, privacy, the outside allowlist (`serve.py`), `embed.py` |
| `src/fri/fri_agent.py` | Message handling: addressing, bursts, follow-ups, owner controls, the background heartbeat |
| `src/fri/fri_chat.py`, `fri_provider.py` | The model clients (Claude, and OpenAI on the ChatGPT plan or an API key), reply schema, provider tiers |
| `src/fri/persona/` | Fri's voice and instructions (`VOICE`, `INSTRUCTIONS`, re-exported by `fri_chat.py`) |
| `src/fri/agent/tools/`, `surface/tools/` | The native tool registry, schemas, specs and the executor |
| `src/fri/fri_runner.py`, `fri_actions.py`, `fri_outcomes.py` | A turn's tool loop, the tools' execution fences, and truthful receipts |
| `src/fri/fri_conversation.py`, `fri_context.py`, `fri_mentions.py`, `fri_images.py`, `fri_history_search.py` | Context: the live channel view, provenance, pings, images, history search |
| `src/fri/fri_memory.py`, `fri_memory_tools.py`, `fri_memory_panel.py`, `fri_member_summary.py`, `privacy.py` | Notes, `search_memory`/`remember`/`forget`, server lore and self-model, member memory controls |
| `src/fri/fri_lookback.py` | The look back after a conversation: lessons from members' reactions |
| `src/fri/fri_panel.py`, `fri_requests.py`, `fri_reviews.py`, `previews.py` | The `/fri` panel, member requests, owner reviews |
| `src/fri/fri_social.py`, `fri_workspace.py`, `fri_times.py` | Scheduled tasks (`schedule_task`, `list_tasks`, `cancel_task`), game-night cards, saved work and owner-DM post previews, Discord timestamps |
| `src/fri/fri_server.py` | The server look, and threads, polls and pins on request |
| `src/fri/fri_memes.py`, `fri_presence.py`, `state/fri_responses.py`, `fri_reply_checks.py` | Reactions, status, conversation endings, reply checks |
| `src/fri/gene_controls.py`, `fri_watch.py`, `fri_fixes.py` | Gene's command catalog, watching Gene, following up on fixes |
| `src/fri/fri_protocol.py`, `subscription.py`, `fri_errors.py` | The controller contract, the ChatGPT sign-in, failure categories |
| `src/fri/jpcall/` | The optional voice-call feature ([docs/jpcall.md](docs/jpcall.md)) |
| `src/fri/fri_eval.py`, `fri_*_eval.py` | Isolated live model checks (`python -m fri.fri_eval`) |
| `tests/` | Unit tests; no Gene needed |
| `integration/` | Suites against the in-repo controller (`state/`, `compat_tests/`, `replay/`), plus `shard.py` for CI |
| `scripts/` | `offline-checks.sh`, `connect_chatgpt.py`, `capture_persona_golden.py`, `jpcall_owner_recording.py` |
| `ops/` | `Dockerfile` for the runtime image. The production Compose files (`ops/fri-embedded.yml`, `ops/red-embedded.yml`) live in [HumanMint/gene](https://github.com/HumanMint/gene) |

## Contributing

```sh
uv sync --frozen
uv run --no-sync pytest -q && uv run --no-sync ruff check .
scripts/offline-checks.sh setup fri                  # unit, state, integration, ruff need no Gene checkout
scripts/offline-checks.sh check unit state integration ruff
GENE_REPO=../gene scripts/offline-checks.sh setup    # also the red leg: once per pinned Gene commit
scripts/offline-checks.sh check                      # every leg, network denied
```

[docs/contributing.md](docs/contributing.md) explains the integration pin, the offline checks, CI and
reviews. This repository is public: never commit tokens, session files, real IDs or member messages.

## Docs

- [Quickstart](docs/quickstart.md): run Fri in your own test server.
- [Architecture](docs/architecture.md): the pieces, a message's path, the contract, trust boundaries.
- [Contributing](docs/contributing.md): the integration pin, offline checks, CI and pull requests.
- [Operator runbook](docs/operations.md): every behavior and fence in detail, plus the production
  install, releases and rollback (maintainers).
- [Limits and settings](docs/limits.md): the numbers behind each feature, and the owner's settings.
- [Voice calls](docs/jpcall.md) and [their evaluation](docs/jpcall-evaluation.md).
- [Integration pair](docs/integration-pair.json): the Gene commit Fri's red leg is tested against.
- [Extraction provenance](docs/extraction.json): Fri was split out of Gene at commit `7bdf6af`.
- [Gene's README](https://github.com/HumanMint/gene#readme): Red, the maintainer tooling and Gene's own setup.

## Credits

Fri is maintained by [HumanMint](https://github.com/HumanMint). Early implementation was developed with
[OpenAI Codex](https://openai.com/codex/), using GPT-6 Astra and GPT-6.1 Sol. Ongoing development uses
**Gemini**, **Claude** and **Codex**: Gemini leads architecture, planning, coordination and independent
code reviews; Claude handles implementation and integration; Codex contributes code, tests and reviews.

## License

Fri is licensed under the [MIT License](LICENSE).
