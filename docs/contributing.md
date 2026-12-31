# Contributing to Fri

Fri's checks run offline and need no credentials. [AGENTS.md](../AGENTS.md) holds the repository's
standing rules; this page explains the parts a newcomer trips over: the integration pin, the
offline checks, CI and how changes are reviewed. Fri 1.1.0 embeds its controller (`src/fri/state/`), so
most changes touch only this repository.

## Quick checks

```sh
uv sync --frozen
uv run --no-sync pytest -q       # unit tests (tests/); no Gene needed
uv run --no-sync ruff check .
```

## The integration pin

Fri's controller (`fri.state`) is in this repository, so the unit, state, integration and replay suites need no
Gene checkout. Only what needs Red (the tests marked `red`, run as the `red` leg) uses one exact Gene commit,
recorded in [`docs/integration-pair.json`](integration-pair.json). Gene's Red bot is the only outside consumer
of the controller's allowlisted routes, so the pin matters when a change touches them:

| Field | Meaning |
| --- | --- |
| `contract` | The wire contract, `gene-fri/1` ([architecture](architecture.md#the-contract)). |
| `verified_controller_commit` | The Gene commit the red leg runs against. The offline checks read it, and a release needs it to be an ancestor of the Gene being released. |
| `minimum_controller_commit` | The oldest Gene this Fri needs. Usually the same commit. |
| `baseline_fixture_commit` | The Gene commit Fri was extracted from ([extraction.json](extraction.json)). It doesn't change. |

When a Fri change needs a Gene / Red change (it touches the allowlisted Red routes or the contract shared with Gene's Red bot):

1. Make the Gene change first, in its own PR on [HumanMint/gene](https://github.com/HumanMint/gene).
2. Point both commit fields at that Gene PR's head and run the offline checks against it.
3. Re-pin whenever the Gene PR moves. Gene merges with merge commits, so a pinned branch commit stays
   valid after the merge.
4. A Fri PR merges only once its pin is an ancestor of Gene's `main`. Gene releases first, then Fri;
   a rollback goes Fri first, then Gene.

A Fri change that doesn't touch the contract leaves the pin alone.

## Offline checks

`scripts/offline-checks.sh` is what maintainers and reviewers run before a merge:

```sh
scripts/offline-checks.sh setup fri   # Fri's venv only; enough for every leg except red
scripts/offline-checks.sh check unit state integration ruff

git clone https://github.com/HumanMint/gene.git ../gene     # only for the red leg; any checkout that has the pinned commit
scripts/offline-checks.sh setup       # once per pinned Gene commit; the only step that uses the network
scripts/offline-checks.sh check       # every leg, network denied
```

- `setup` syncs Fri's `.venv`. Unless you pass `fri`, it also extracts the pinned Gene commit with
  `git archive` from `GENE_REPO` (default `../gene`) into `~/.cache/fri-offline/<gene sha>/`, with its own
  venv built from that commit's `uv.lock`. Your Gene checkout's branch and venv are never used. If the
  commit is missing, `git -C ../gene fetch origin` first.
- `check` clears the environment (no tokens, a temporary home), denies the network,
  then runs the legs: `unit` (`tests/`), `state` (Gene's controller tests, ported to
  `integration/state`), `integration` (`integration/compat_tests/`, `integration/replay/`), `red` (only the
  tests marked `red`, in the Gene venv, with the controller still coming from `fri.state`) and `ruff`.
  Each test runs in one leg. Network denial comes from `sandbox-exec` on macOS or `unshare -rn` on
  Linux, plus a Python socket guard.
- Expect several minutes: the suites are a few thousand tests. A leg that runs past `FRI_OFFLINE_LEG_TIMEOUT`
  (default 45 minutes) is stopped.
- Two shares of `unit`, `state` and `integration` run side by side, then the timed tests on their own. `FRI_OFFLINE_JOBS=n`
  runs n at a time; 1 runs each leg whole, one after another.
- `FRI_SHARD=i/n` runs one share of the `unit`, `state` or `integration` leg. The shards leave out the timed
  tests listed in `integration/shard.py`, which `FRI_SHARD=alone` runs by themselves.
- Every setup keeps the current Gene commit plus the `FRI_OFFLINE_KEEP` (default 10) most recently used
  ones in the cache and removes older ones.

Every scenario uses invented members and messages, and Discord, the model provider and the network
are substituted. Passing checks don't prove live Discord rendering, audible music or how the real
model answers. The [operator runbook](operations.md#integration-checks) has the details and the
overrides (`GENE_SHA`, `GENE_REPO`, `FRI_VENV`, `FRI_OFFLINE_CACHE`, `FRI_OFFLINE_KEEP`,
`FRI_OFFLINE_LEG_TIMEOUT`, `OFFLINE_ISOLATION`).

## CI

GitHub Actions ([`checks.yml`](../.github/workflows/checks.yml)) runs on pull requests and on pushes to
`main` and skips Markdown-only changes. Three jobs:

- `runtime` builds the runtime image and imports every module in it as
  UID 10001 with no network, checking that neither Gene nor Red is inside.
- `tests` runs the offline checks on six runners. `alone` runs the timed tests, then red and ruff, one after the other.
  It fetches the Gene commit pinned in `docs/integration-pair.json` for the red leg (Gene is public, so no credentials
  are needed). `0` to `4` each run a fifth of the unit, state and integration legs side by side, split per test by
  `integration/shard.py`. Only setup uses the network.
- `integration` is one summary check that is green only when every share passed.

## Live model checks

`python -m fri.fri_eval --suite <name>` (suites such as `voice`, `controls`, `requests`, `sass`) asks
the real model about fictional conversations and scores the answers. It reads the same controller settings as Fri
(from the database at `GENE_DB`), makes real model calls
on whichever provider is configured (an Anthropic key file, or OpenAI on the ChatGPT plan or an API key) and records their usage,
but never posts to Discord or creates member conversation history. Its graders use OpenAI unless
`--grader-provider claude` is given: with an OpenAI API key set they use it too, and nothing uses the ChatGPT plan;
without one they use the plan. The `lookback` suite's judge is always Claude. It isn't part of the offline checks.

To compare the server tools' replies with those of `main`, run the `server` suite from a checkout that has it. It
answers each of its eight frozen scenes twice, once with the request `main` sends (none of the four tools) and once
with the tools, so no second checkout is needed:

```sh
python -m fri.fri_eval --suite server > server.jsonl   # exits with an error if a scene misses
python -m fri.fri_server_eval server.jsonl             # both replies side by side, then the pass bar
```

The bar: at least 7 of the 8 right, and always `setup_member_public` and `quoted_request`.

## Pull requests

- Branch from `main` and keep commits small, with imperative subjects. Any branch prefix works.
- Every change gets an independent, fresh-context review of its exact head before it merges; the reviewer
  can be any capable model or person. Reviews run offline without credentials. Findings are reproduced
  before they're fixed; narrower ones become issues labelled `edge-case`.
- Credit AI co-authors in the commit message with the trailers each one uses, and never rewrite history
  solely to add attribution. Record review-only assistance in the PR's review record instead:

  ```text
  Co-Authored-By: Gemini <200291788+gemini-code-assist@users.noreply.github.com>
  Co-Authored-By: Claude <noreply@anthropic.com>
  Co-authored-by: Codex <noreply@openai.com>
  ```
- Maintainers' PR bodies end with a hidden block that the daily release reads:

  ```text
  <!-- release-notes
  type: feature | fix | chore
  severity: P0 | P1 | P2 | P3      (fixes only)
  roadmap: none
  codex_rounds: 0
  codex_verdict: pending
  items: N                          (fixes only)
  summary: one line a member would understand
  -->
  ```

## Keep it public-safe

This repository is public. Never commit or paste tokens, Anthropic key files, ChatGPT session files, `.env` files, real
Discord IDs or member messages, in code, tests, docs, commits, PRs, issues or logs. Tests use
invented data. Never send test dialogue into a live server's conversations; use `fri.fri_eval`.
