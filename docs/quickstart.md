# Try Fri in your own server

This runs Fri and its embedded controller (a SQLite-backed FastAPI app inside the Fri process) on your
machine, with Fri answering in one channel of a Discord server you own. Gene's Red bot, music and the
production setup aren't part of it; see [What's left out](#whats-left-out).

## What you need

| You need | Why |
| --- | --- |
| `git`, and [`uv`](https://docs.astral.sh/uv/getting-started/installation/) | `uv` builds the environments and fetches Python 3.11 if you don't have it. |
| A Discord application with a bot user, just for Fri | Fri's own identity and token. |
| A test server you own, with a text channel for Fri | Fri serves one server, and you are its owner. Don't start in a real community. |
| Model access: an Anthropic API key, a ChatGPT plan that can sign in Fri or an OpenAI API key, or one of each ([below](#3-connect-model-access)) | Fri needs at least one to answer. |
| Private local storage | The embedded controller stores Fri's memory in a SQLite database, in its own directory. |

**About model access.** Fri talks to two providers and fails over between them:

- **Claude (the default on a fresh install).** Fri reads an Anthropic API key from a file and calls the
  Claude Messages API. No ChatGPT plan is needed.
- **ChatGPT plan.** A *Sign in with ChatGPT* plan token for OpenAI's Responses API, registered through a
  browser sign-in by `scripts/connect_chatgpt.py`. Whether every account or plan can authorize a
  self-hosted agent this way isn't established; if yours can't, the script saves nothing and says so.
  With no Anthropic key file, Fri fails over to this automatically; you can also switch the owner setting
  `model_provider` to `chatgpt`.

- **OpenAI API key (optional).** With `FRI_OPENAI_KEY_FILE` set, Fri's OpenAI calls use that key, billed per
  call, instead of the plan. While Claude is the chosen provider, the backup follows the Claude model: Opus →
  `gpt-6.3-astra` at the same effort, Sonnet → `gpt-6.2-sol` at medium, Haiku → `gpt-6.1-terra` at medium.
  Without the setting, the plan is used.

Configure Claude and OpenAI, and a billing or auth failure on Claude falls over to OpenAI on its own. Without either,
Fri still logs in, reaches its controller and answers `fri show settings`, but every reply that needs a
model fails: members get a short notice, and the owner gets one DM. The default models map between
providers by tier (`gpt-6.2-sol` conversation → `claude-opus-5-6`, `gpt-6.1-terra` → `claude-sonnet-5-6`,
`gpt-6-luna` background work → `claude-haiku-5-5`), so the plan has to offer those GPT models if you use it. With an OpenAI API key and Claude chosen, the backups above apply
instead.

## 1. Create Fri's Discord application

1. In the [Discord Developer Portal](https://discord.com/developers/applications), choose
   **New Application** and name it, for example "Fri (test)".
2. Under **Bot**, choose **Reset Token** and keep the token for step 2. It's a password: never paste it
   in chat, an issue or a commit.
3. Still under **Bot**, turn on **Message Content Intent**. That is the only privileged intent Fri needs
   (no Server Members or Presence Intent).
4. Copy the **Application ID** from **General Information** for the invite link.
5. In Discord, turn on **User Settings > Advanced > Developer Mode** so you can right-click to copy IDs.
   Copy your test server's ID, your own user ID, and the ID of the channel Fri should answer in.

If you also run Gene's Red bot, it needs a separate application of its own.

## 2. Set up Fri

Clone `main` and install the locked dependencies:

```sh
git clone https://github.com/HumanMint/fri.git
cd fri
uv sync --frozen
```

Create `.env.local` privately without overwriting an existing file, and create sibling private
storage directories:

```sh
(umask 077; set -C; cat .env.example > .env.local)
mkdir -p -m 700 .state/controller .state/fri-data .secrets
```

If `.env.local` already exists, keep it and ensure it has mode `0600`. With the example below, fill in
the Discord token and IDs from step 1, edit existing settings in place, and add each missing key once.
Generate two distinct random service tokens of at least 32 characters and
keep them private (for example, generate each with `uv run --no-sync python -c 'import secrets; print(secrets.token_urlsafe(32))'`).
Do not reuse the Discord token. The values below are placeholders, not credentials:

```dotenv
DISCORD_TOKEN=<your-bot-token>
GENE_FRI_TOKEN=<first-private-service-token>
GENE_RUNTIME_TOKEN=<second-private-service-token>
GENE_GUILD_ID=<your-server-id>
GENE_OWNER_ID=<your-user-id>
GENE_WORKSHOP_CHANNEL_ID=<your-channel-id>
GENE_DB=.state/controller/gene.sqlite3
FRI_DATA=.state/fri-data
FRI_ANTHROPIC_KEY_FILE=.secrets/anthropic-key
FRI_CHATGPT_AUTH=.secrets/fri-chatgpt.json
# FRI_OPENAI_KEY_FILE=.secrets/openai-key
FRI_CONTROLLER_LISTEN=127.0.0.1:0
```

Keep only the model lines you use. `FRI_ANTHROPIC_KEY_FILE` and `FRI_CHATGPT_AUTH` default to container paths
(`/auth/anthropic-key`, `/auth/session.json`) that don't exist on a workstation. Uncomment
`FRI_OPENAI_KEY_FILE` only if you use a key, because then the ChatGPT plan isn't used.

The embedded controller uses the same IDs and tokens from this file; no separate Gene controller
is needed. `GENE_DB` is required at startup, and its directory and Fri's data directory (`FRI_DATA`) must be
separate, neither inside the other. `FRI_CONTROLLER_LISTEN` is the one outside listener, which serves only
the routes Gene's Red bot needs; `127.0.0.1:0` picks a free local port.

Optional extras: `FRI_TIMEZONE` (an IANA zone for reminders, default `America/Los_Angeles`),
`FRI_CHAT_CHANNEL_ID` (a channel where every message counts as talking to Fri), `FRI_WEB_SEARCH_ENABLED=true`
(public web research, below), and `GENE_BOT_ID` and
`GENE_PREFIX` if Gene's Red bot shares the server. The `GENE_*` names are kept for compatibility; they
don't grant Fri anything Gene's controller doesn't.

## 3. Connect model access

Pick one option, or set up A with B or C for automatic failover.

**Option A: Anthropic API key (the default on a fresh install).** Save your key to `.secrets/anthropic-key`
and lock it down:

```sh
(umask 077; cat > .secrets/anthropic-key)   # paste the key, then Ctrl-D
chmod 600 .secrets/anthropic-key
```

and keep `FRI_ANTHROPIC_KEY_FILE=.secrets/anthropic-key` in `.env.local`. Never paste the key into chat, an
issue or a commit. Fri keeps a monthly soft spend guard: past it, traffic moves to OpenAI if it is
connected.

**Option B: Sign in with ChatGPT.**

```sh
uv run --no-sync python scripts/connect_chatgpt.py
```

It opens a browser page to sign in with ChatGPT and approve Fri, and waits up to 10 minutes for the
answer on a local `127.0.0.1` port. On success it saves three private files in `.secrets/`:
`fri-chatgpt.json` (the session Fri reads), `fri-chatgpt-registration.json` and
`fri-hostinger-id.json` (Fri's agent registration and host identity, kept for reconnecting; the name is
a compatibility name). Fri renews the session itself and rotates its refresh token, so never run two Fri
processes on copies of the same session. Fri sets no token budget: use counts against your plan's limits.
Keep `FRI_CHATGPT_AUTH=.secrets/fri-chatgpt.json`.

**Option C: OpenAI API key.** Save the key the same way as in option A, to `.secrets/openai-key`, and uncomment
`FRI_OPENAI_KEY_FILE=.secrets/openai-key`. It replaces option B's sign-in. Calls are billed to the key;
OpenAI stops them at a limit only if "Enforce a hard limit" is on or the key has a hard limit of its own.

## 4. Invite Fri

Build the invite link with your application ID:
`https://discord.com/oauth2/authorize?client_id=<application ID>&scope=bot%20applications.commands&permissions=2815059004869696`.
Those permissions are View Channels, Send Messages, Send Messages in Threads, Embed Links, Attach Files,
Read Message History and Add Reactions, plus Create Public Threads, Create Polls and Pin Messages for what members
can ask Fri to make. Without one of the last three, Fri names it when asked. Fri needs no Administrator, Manage Server or voice permission.
Make sure Fri can see and post in the workshop channel.

## 5. Run Fri

```sh
uv run --no-sync --env-file .env.local fri
```

Fri starts the embedded controller with those settings, logs in to Discord, registers `/fri` in your server
and starts its background heartbeat. It stays invisible unless `FRI_PRESENCE=online`. Ctrl-C stops it.
`.state/fri-data/fri-health.json` shows whether it's connected.

## 6. Say hi

In the workshop channel, as the owner:

1. `fri show settings`: Fri posts its current behavior settings. It needs no model call, so it proves
   Discord, the controller and the IDs line up.
2. A fresh controller starts with Fri **switched off**: it answers only your settings requests. Say
   `fri change your settings: turn yourself on`. Fri drafts a preview with an **Apply** button (one
   model call); nothing changes until you press Apply.
3. Now talk to them: say "fri", @mention them or reply to them. Short follow-ups keep the thread going.
   `/fri` opens the private panel with settings and memory controls. "what do you remember about me?"
   and "forget me" work at any time.

Plain "fri" works in the workshop and in channels the controller lists (`FRI_CHANNEL_IDS` in `.env.local`). Elsewhere in the server, an @mention gets a single reply in a channel Fri and the member can read.

## What's left out

- **Music and Gene's commands.** Fri hands `play`, `skip`, `queue` and similar to Gene's Red bot
  through the controller. Without Red and its audio node, those requests don't play anything. Gene's
  README covers running Red locally.
- **Public web research** is off until you set `FRI_WEB_SEARCH_ENABLED=true` in `.env.local`. It works on
  both providers and uses whichever answers the turn.
- **Production.** Server installs, releases and rollbacks are maintainer operations in the
  [operator runbook](operations.md) and Gene's `ops/maintainer/`. Nothing here deploys anything.

## Troubleshooting

| You see | Do this |
| --- | --- |
| `discord.errors.LoginFailure: Improper token has been passed.` | `DISCORD_TOKEN` is wrong or was reset; copy a fresh one from **Bot > Reset Token**. |
| `PrivilegedIntentsRequired` | Turn on **Message Content Intent** for Fri's bot (step 1). |
| `another fri process already owns this data directory` | A Fri is already running on this `FRI_DATA`; stop it first. |
| Fri is online but silent | Check you're in the workshop channel, that Fri can read it, and that you turned Fri on (step 6). Fri logs why a ping went unanswered: `Mention <channel>/<message> not answered: <reason>`. |
| Fri answers that they need a model sign-in, or couldn't renew it | Check your Anthropic or OpenAI key file, or run step 3 option B again. |
| `GENE_DB must be set` or `GENE_DB must be in a different directory from FRI_DATA` | Set `GENE_DB` to a file in a directory that is neither `FRI_DATA` nor inside or around it (step 2). |
| `/fri` doesn't appear | Re-invite with the `applications.commands` scope, then restart Fri. |
