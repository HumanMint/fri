# Limits and settings

The numbers behind Fri's features. [operations.md](operations.md) explains how the features work.

## Conversations

- **Turns.** A member gets 8 turns in DMs and the `/fri` panel (`dm_turns`) and 20 in channels
  (`public_turns`) per 30 minutes. The next one starts a random cooldown of 10 to 20 minutes, with one
  notice. The owner has no limit.
- **Operational requests**, such as pausing the music: 12 per member and server in 30 minutes, the owner
  included. Fri's own question about such a request can be answered once, within 5 minutes; that counts too.
- **Volume** goes from 1 to 100. Fri can't mute, and offers to pause instead.
- **A bare "stop", "pause", "resume" or "skip"** works only if this member used a music command in this
  conversation in the last 2 minutes. Otherwise they name the thing: "stop the music", "skip track".
- **A burst** is at most 5 messages, 4,000 characters and 5 seconds. "fri play" and then the song within
  the 5 seconds is one request, and so is "fri volume" and then the number.
- **A photo on its own** counts with the member's next message if nothing came between them and it is at
  most 60 seconds old.
- **Replying to a message**, Fri's own included, shows Fri that message if it is at most 7 days old. Left
  out are messages by webhooks, other bots and members with memory off, and ones from before their author
  last changed or removed a note, changed or cleared their summary, or erased their memory. In such a turn
  Fri can't save notes, drafts, saved work, posts, settings or tasks, and the only questions Fri keeps open
  are which song and what volume. Nor does Fri take a volume from that message. When everything shown is Fri's
  own, Fri can still set 100, or 10 or 20 up or down from the volume just read.
- **Follow-ups** work without "fri" for 120 seconds after a reply, or 300 seconds after Fri asked
  which song, what volume or what to look up. In the first case, two messages from other people end it
  sooner. A reaction or silence from
  Fri doesn't extend it.

### Endings

Fri can answer with text, with one reaction, or not at all.

- Nine fixed closing phrases ("got it", "all good now") skip the model. That takes a last exchange that Fri
  marked as finished, at most 120 seconds ago, with no open question and no sign of distress.
- Reactions come from a list of nine emoji, on a message at most 5 minutes old: one per member and channel
  in 90 seconds, and one per channel in 15 seconds.

## Notes and summaries

- A conversation keeps up to 10 notes per member, at most 3 per category, for 90 days. A note is at most
  180 characters, and repeating it renews its date.
- Edit and Remove need a press at most 5 minutes old, and notes that haven't changed since. Except in
  "preferences" and "avoid", the new text must be a short first-person statement.
- A projects note stays in the conversation it was said in until the member presses **Share server-wide**
  in My memory. That works only in a private conversation, takes a second press, and is refused if the note
  drew on someone else's words.
- The last 6 exchanges with a member in each conversation are kept, for at most 7 days.
- A member summary is at most 500 characters. Since 2026-12-31 no new ones are built; those kept last 30 days.

## Game nights

- A card has 2 to 4 different times, each between 1 minute and 30 days ahead. A time that a clock change
  skips or repeats is refused.
- The title is at most 100 characters, taken from the organizer's own message.
- At most 2 active plans per organizer, 10 per server and 100 people per plan.
- Only the organizer publishes, cancels or picks the final time. Members switch their times on and off, and
  choose Going, Maybe or Cannot once it is final. The same press delivered twice counts once.
- An unpublished card expires after 15 minutes. A plan goes one day after its latest time, and erasure
  deletes a member's plans and votes.
- Cards work only in channels Fri may chat in, each press checks the member's access again, and nobody is
  pinged.

## Saved work

- Up to 30 items per member, each kept for 30 days after its last edit. The title is at most 100
  characters, the text 4,000.
- Saving takes a clear request and memory on. In a channel, new text must be word for word from the
  member's own message.

## One-off posts

- Only the owner can prepare one, and only in their DM with Fri. A post is at most 1,900 characters as
  Discord counts them (UTF-16 units).
- The target is an ordinary text or announcement channel, not age-restricted, where the owner and Fri can
  both see and send.
- The preview lasts 15 minutes. After **Send once**, sending must start within 5 minutes.
- Editing the draft cancels posts that haven't gone out, and is refused while one is being sent.
- Each post gets one attempt of at most 25 seconds. It follows no redirect and
  pings nobody.

## Threads, polls, pins and the server's setup

- On a clear request in the member's current message, and in the channel they ask in: one public thread, poll or
  pin per message, made at once. Only where Fri may chat, never in a private thread.
- The member needs the Discord permission for it as much as Fri does (Create Public Threads, Create Polls or Pin
  Messages). Fri names a missing one. Fri's role may hold Administrator (rule of 2026-12-31): then the member's own
  rights and the configured channels are still the limit.
- A thread title is at most 100 characters and starts on the request itself. A poll has a question of at most 300,
  2 to 10 answers of at most 55, and runs 1 hour to 32 days (24 hours unless they say). A pin takes the message they
  replied to, or one in this channel they linked.
- An edited or deleted request stops it. Each is sent once. Without an answer from Discord Fri says it isn't sure,
  and doesn't try again.
- In a reply to a message, Fri can pin but not open a thread or post a poll, as with other things Fri saves.
- Asked about the server's setup, Fri reads it fresh. In the owner's DM that is every channel the owner can see, who
  sees it, role rights and server settings. Anywhere else it is only channels everyone can read, and roles Discord
  shows to everyone (listed separately, or that anyone may mention). Long lists are cut, and say so.

## Owner settings

The owner changes these by asking Fri in a DM or in a channel where Fri chats; the three notes settings
only in a DM. Fri shows a preview, which expires after 10 minutes. Models here are named as on the ChatGPT
plan and must be in Fri's model catalog; with Claude selected, the
[matching Claude model](quickstart.md#what-you-need) does the work. Effort is low, medium or high.

| Setting | Default | Range | What it does |
|---|---|---|---|
| `enabled` | off | | Fri as a whole |
| `proactive` | on | | Speaking up unasked |
| `support_dms` | on | | Talking with members in DMs |
| `attention_model`, `attention_effort` | `gpt-6-luna`, low | | Deciding whether to speak up |
| `heartbeat_seconds` | 180 | 60–1800 | Shortest gap between two such decisions in one channel |
| `dm_turns` | 8 | 3–30 | Turns per 30 minutes in DMs and the panel |
| `public_turns` | 20 | 5–60 | Turns per 30 minutes in channels |
| `cooldown_min_minutes`, `cooldown_max_minutes` | 10, 20 | 10–20 | Length of the cooldown |
| `voice_notes`, `attention_notes`, `learning_notes` | empty | 1,500 characters each | The owner's extra guidance |
| `learning_enabled` | on | | [Looking back at how replies went](#looking-back), and using the lessons from it |
| `learning_first_minutes` | 30 | 15–360 | Unused since 2026-12-31, as are the next, `history_batch`, `history_daily_messages` and `learning_notes`: the gap between the old learning passes |
| `learning_later_minutes` | 360 | 60–1440 | The same gap afterwards |
| `history_days` | 7 | 1–14 | How far back Fri reads a channel when asked (at most 7, pins aside) |
| `history_batch` | 30 | 5–40 | Messages per pass |
| `history_daily_messages` | 360 | 30–720 | Messages per day |
| `summary_model`, `summary_effort` | `gpt-6-luna`, medium | | Unused since 2026-12-31: the old learning and member summaries |
| `status_enabled` | off | | Generated status lines |
| `status_model`, `status_effort` | `gpt-6-luna`, low | | Writing them |
| `status_rotation_minutes` | 360 | 60–720 | How long one line stays |
| `meme_enabled` | off | | Reacting to memes |
| `meme_model`, `meme_effort` | `gpt-6-luna`, medium | | Judging them |
| `meme_interval_minutes` | 30 | 15–360 | Gap between checks |
| `meme_daily_checks` | 24 | 2–48 | Posts judged in 24 hours |
| `meme_daily_reactions` | 4 | 0–8 | Reactions in 24 hours |
| `reply_check_enabled` | off | | Unused since 2026-12-31, as are the four below: [looking back](#looking-back) does this now |
| `reply_check_private` | off | | Reply checks in DMs too |
| `reply_check_model`, `reply_check_effort` | `gpt-6-luna`, low | | Judging them |
| `reply_check_minutes` | 30 | 10–720 | Gap between batches once caught up; 2 minutes before that |
| `reply_check_daily_pairs` | 120 | 10–400 | Pairs per day |

- **Status lines.** One attempt per 24 hours, a failed one included, for up to 4 lines unlike the last 12.
  None while Fri is invisible. From the channels, only topics from a fixed word list reach the
  model, never the messages.
- **Memes.** A check reads the last 20 messages of each channel, at most 24 hours old, and judges at most 2
  new posts in all. Fri reacts at most once an hour, and only when sure. The record of a judged post lasts
  3 days.
- **The old learning passes.** Nothing starts one since 2026-12-31. Their last reports go out and last 7 days.

### Channels and the learning role

These come from Fri's environment: channel IDs separated by commas without spaces, and one role ID.
The lists, not Fri's permissions in Discord, decide where Fri listens, joins in and learns, also when its role is an
administrator. A direct ping is answered anywhere, but a channel outside the lists teaches Fri nothing.
Memes and status lines skip age-restricted channels even if they are listed.

| Variable | What it opens | Empty |
|---|---|---|
| `FRI_CHANNEL_IDS` | Where Fri chats and [looks back](#looking-back), public threads included. The workshop channel always counts. | Workshop only |
| `FRI_HISTORY_CHANNEL_IDS` | Channels Fri can also read and search when asked. | None |
| `FRI_LEARNING_ROLE_ID` | The one role whose members the old learning passes read. | Nobody |
| `FRI_MEME_CHANNEL_IDS` | Where Fri looks for memes: the first 3. Fri can also read these when asked. | No meme checks |
| `FRI_STATUS_CONTEXT_CHANNEL_IDS` | Where status lines take topics from: the first 2, 20 messages each from the last 7 days. | Lines without topics |

## Looking back

- One look per channel, 5 minutes after Fri's last reply there. A newer reply starts the wait again, for at most 12 minutes
  after the first. In a busy channel it looks at once when 25 messages came after a reply, since Fri keeps only the last 30 in
  view. A reply less than a minute old then waits for the next look. At most 60 looks a day (UTC, counted since Fri started). A restart drops the looks that were waiting.
- Never in DMs, private threads or channels outside Fri's lists, nor from an outside invitation, a reply that wasn't kept word
  for word, or one that drew on a member summary.
- A lesson is at most 160 plain letters: no digits, links, mentions, quotation marks or names, no capital inside a sentence
  except in I, Fri, OK, TLDR, DM, FAQ, URL and GIF, no six words in a row from the chat it came from, and no single word from there of two
  letters or more, apart from fixed lists of common and style words and the phrase "a couple of". A member's
  name is refused even if it's one of those. If only such ordinary words are in the way, the look asks its small model once
  to say the lesson without them; a ping of Fri itself doesn't count as a name. A lesson with a name, or anything that may be private, gets no second try.
- A member can also say outright how Fri should reply, in the message Fri just answered or in a Discord reply to a post up to 7
  days old. That teaches a lesson, but counts neither for nor against the lessons Fri used, and isn't a miss. The lesson
  is then only that member's, not that of others who reacted. The old post is read only if Fri's answer drew on it and nothing it
  drew on was edited, deleted or erased since; a look that read one keeps no joke or taste. Fri keeps a member's last 6 exchanges
  in a channel, so a reply to an older post than that starts no look. If Fri answers with an emoji or not at all, there is no look, so it teaches nothing.
- One member's reaction changes how Fri answers that member. A second member showing the same makes it everyone's.
- A member can add or change 2 lessons a day. Nobody changes or drops one that somebody else also backs, unless they both do.
- Only the lessons the look says a reaction was about are counted. Each member's say on a lesson is one balance from 2 for it to 2 against. A miss takes one away, a good reaction gives one back.
  A lesson goes once a member is at 2 against: after two misses if nothing was counted before, after four from its best. One for
  everyone needs that from two members, so one member alone never drops it, and one member's good reactions don't cancel another's
  misses. It also goes after 30 days unused, or when a member behind it erases, or a message it rests on is edited or deleted.
- A message edited before the look reads it counts as it stands then, but only for a lesson: that look keeps no joke or taste, and
  no note from that message. One edited while the look runs, or deleted at any time, or
  one Fri was still answering when it was edited: that look keeps nothing. An edit from before the look that reaches the
  controller only after the lesson was kept takes the lesson along.
- The helped and hurt counts hold no words. They go with "forget me" and memory off, and stay when the message behind one is
  edited or deleted, or its channel goes. At worst a style lesson is dropped a little early or late.
- Kept: 12 lessons for everyone and 3 per member; the ones unused longest go first. A reply sees at most 5.
- The check on what is kept doesn't stop a lesson that isn't about style ("Say it is done even when the tool failed."). So a
  lesson's text never stands as an instruction, and Fri is told to follow it for length, order and tone only.
- Once a member behind a lesson erased or turned memory off, through Fri or Gene, no later request has it, even for a reply
  already being prepared. One gap: Fri carries out a "forget me" said to it at least 1.5 seconds after it arrives, and a
  reply that first reads its context in between can still use the lesson.
- Only while learning is on, and only if the Claude reply model is a Sonnet: a reply with lessons that Claude Sonnet 5.5 refuses
  isn't tried on another Claude model, and one that Sonnet 5.6 refuses only on Sonnet 5.5, since Sonnet 5 can't take the
  instruction for lessons where it stands.
- Also with lessons only: Claude Sonnet 5.6 may get a question wrong that asks for nothing but a calculation's result, as
  Anthropic warns for an instruction right after one.
- A look keeps at most 1 lesson, 2 notes, 2 server jokes and 2 tastes of Fri's own.
- Jokes and tastes from a channel not everyone can read stay in that channel, also if it's opened later: at most 40 and 25 of them,
  beside the same number for the whole server. New ones there stay local too, as long as Fri's replies there draw on local ones.
- The daily check runs once in 24 hours at most, after 3 new misses, and takes at most one step.
- A miss is kept for 30 days as four labels from fixed lists. A privacy change by anyone who showed it deletes it at once.
  Editing or deleting a single message doesn't.

## Telling the reporter

If the report is erased, or a check stops holding, while the reply is on its way, the outcome is recorded
as `invalidated`, without the message's ID, and is never tried again. Fri deletes the reply and tells the
owner why, or says that Discord didn't allow it. Going back to 1.1.0 keeps these marks: it reads the same
table and refuses them too.

## Web lookups

A search query is at most 240 characters. With memory on, the last 3 results stay with the member's
conversation for 24 hours, so Fri can name their sources later.

## Sharing images

- Needs `FRI_WEB_SEARCH_ENABLED`. A model (`meme_model`) looks at each image first, and only one it accepts
  is posted.
- Only posts rated general (`g`), and none that is deleted, banned, flagged or pending.
- Searches go to `danbooru.donmai.us` and files come from `cdn.donmai.us`, both over HTTPS, without
  redirects, cookies, proxy settings or compressed answers. The link members see is Safebooru's.
- PNG, JPEG or WebP stills, at most 4 MiB and 20 million pixels.
- Up to 6 results, of which at most 3 are tried, in one attempt of at most 180 seconds.
- An image is shrunk to fit 1600 × 1600 and saved again without metadata. The bytes that were checked are
  the bytes that are sent.
- The request can be 4,000 characters; the label kept with it is at most 240.
- The member's access, the settings and the request are checked before the work and before sending, and the
  request must be at most 5 minutes old.
- If the image can't be attached, or Discord refuses it, Fri sends the link. An unclear failure isn't
  retried.

## Searching old messages

- Fri uses Discord's own search: 2 searches per question, 10 hits per page and 5 excerpts from each, from
  the past 365 days. "Before" a date leaves that day out, in UTC.
- In a channel Fri searches only that channel. In a DM the member names a channel that both
  they and Fri may read.
- A name that fits several members needs a mention.
- Bots, webhooks and members with memory off are left out. Each excerpt is fetched again, and checked once
  more before the answer.
- Results can't be saved. The conversation keeps only a neutral placeholder.
