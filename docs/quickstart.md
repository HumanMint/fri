# Try Fri in your own server

This runs Fri and its embedded Gene controller on your machine, with
Fri answering in one channel of a Discord server you own. Gene's Red bot, music and the production
setup aren't part of it; see [What's left out](#whats-left-out).

## What you need

| You need | Why |
| --- | --- |
| `git`, and [`uv`](https://docs.astral.sh/uv/getting-started/installation/) | `uv` builds the environments and fetches Python 3.11 if you don't have it. |
| A Discord application with a bot user, just for Fri | Fri's own identity and token. |
| A test server you own, with a text channel for Fri | Fri serves one server, and you are its owner. Don't start in a real community. |
| A ChatGPT plan that can sign in Fri ([below](#3-connect-model-access)) | This walkthrough uses ChatGPT sign-in. |
| Private local storage | The embedded controller stores Fri’s memory in a separate SQLite database. |

**About model access.** This walkthrough uses a *Sign in with ChatGPT* plan token for OpenAI's
Responses API. `scripts/connect_chatgpt.py` registers Fri as an agent on your ChatGPT account
through a browser sign-in. Whether every account or plan can
authorize a self-hosted agent this way isn't established. If yours can't, the script saves
nothing and says so. With this walkthrough’s configuration, without a sign-in Fri still logs in,
reaches the controller and answers
`fri show settings`, but every reply that needs the model fails: members get a short notice, and the
owner gets one DM. Fri asks for the controller's chat model for conversation (`gpt-6.2-sol` on a fresh
install with a current Gene), `gpt-6.2-sol` for its own diagnosis calls and `gpt-6-luna` for background work, so your plan
has to offer those models.

## 1. Create Fri's Discord application

1. In the [Discord Developer Portal](https://discord.com/developers/applications), choose
   **New Application** and name it, for example "Fri (test)".
2. Under **Bot**, choose **Reset Token** and keep the token for step 2. It's a password: never paste it
   in chat, an issue or a commit.
3. Still under **Bot**, turn on **Message Content Intent**. **Server Members Intent** is only used by
   the optional history exploration (off by default); Fri never needs Presence Intent.
4. Copy the **Application ID** from **General Information** for the invite link.
5. In Discord, turn on **User Settings > Advanced > Developer Mode** so you can right-click to copy IDs.
   Copy your test server's ID, your own user ID, and the ID of the channel Fri should answer in.

If you also run Gene's Red bot, it needs a separate application of its own.

## 2. Set up Fri

For a fresh clone, use the development branch containing the embedded controller, then install its locked dependencies:

```sh
git clone --branch claude/agent-core https://github.com/HumanMint/fri.git
cd fri
uv sync --frozen
```

Create `.env.local` privately without overwriting an existing file, and create sibling private
storage directories:

```sh
(umask 077; set -C; cat .env.example > .env.local)
mkdir -p -m 700 .state/controller .state/fri-data .secrets
```

If `.env.local` already exists, keep it and edit it instead; ensure it has mode `0600`. In that
file, fill in the Discord token and IDs from step 1, set the local paths below, and add the two
service tokens and listener. Generate two distinct random tokens of at least 32 characters and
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
FRI_CHATGPT_AUTH=.secrets/fri-chatgpt.json
FRI_CONTROLLER_LISTEN=127.0.0.1:0
```

The embedded controller uses the same IDs and tokens from this file; no separate Gene controller
is needed. Its database directory and Fri's data directory must be separate, neither inside the other.
`GENE_CONTROLLER_URL` from the template is replaced by the embedded controller's local address at startup.

Optional extras: `FRI_TIMEZONE` (an IANA zone for reminders, default `America/Los_Angeles`),
`FRI_CHAT_CHANNEL_ID` (a channel where every message counts as talking to Fri), and `GENE_BOT_ID` and
`GENE_PREFIX` if Gene's Red bot shares the server. The `GENE_*` names are kept for compatibility; they
don't grant Fri anything Gene's controller doesn't.

## 3. Connect model access

```sh
uv run --no-sync python scripts/connect_chatgpt.py
```

It opens a browser page to sign in with ChatGPT and approve Fri, and waits up to 10 minutes for the
answer on a local `127.0.0.1` port. On success it saves three private files in `.secrets/`:
`fri-chatgpt.json` (the session Fri reads), `fri-chatgpt-registration.json` and
`fri-hostinger-id.json` (Fri's agent registration and host identity, kept for reconnecting). Fri
renews the session itself and rotates its refresh token, so never run two Fri processes on copies of
the same session. Fri sets no token budget: use counts against your plan's limits.

## 4. Invite Fri

Build the invite link with your application ID:
`https://discord.com/oauth2/authorize?client_id=<application ID>&scope=bot%20applications.commands&permissions=274878024768`.
Those permissions are View Channels, Send Messages, Send Messages in Threads, Embed Links, Attach Files,
Read Message History and Add Reactions; Fri needs no Administrator, Manage Server or voice permission.
Make sure Fri can see and post in the workshop channel.

## 5. Run Fri

```sh
uv run --no-sync --env-file .env.local fri
```

Fri starts the embedded controller with those settings, logs in to Discord, reads the
controller's contract (and refuses to start on an incompatible one), registers `/fri` in your server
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
- **Public web research** is a controller setting (`FRI_WEB_SEARCH_ENABLED` in `.env.local`) and uses
  the same ChatGPT plan.
- **Production.** Server installs, releases and rollbacks are maintainer operations in the
  [operator runbook](operations.md) and Gene's `ops/maintainer/`. Nothing here deploys anything.

## Troubleshooting

| You see | Do this |
| --- | --- |
| `discord.errors.LoginFailure: Improper token has been passed.` | `DISCORD_TOKEN` is wrong or was reset; copy a fresh one from **Bot > Reset Token**. |
| `PrivilegedIntentsRequired` | Turn on **Message Content Intent** for Fri's bot (step 1). |
| `another fri process already owns this data directory` | A Fri is already running on this `FRI_DATA`; stop it first. |
| Fri is online but silent | Check you're in the workshop channel, that Fri can read it, and that you turned Fri on (step 6). Fri logs why a ping went unanswered: `Mention <channel>/<message> not answered: <reason>`. |
| Fri answers that they need a ChatGPT sign-in, or couldn't renew it | Run step 3 again. |
| `/fri` doesn't appear | Re-invite with the `applications.commands` scope, then restart Fri. |
