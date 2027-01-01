# Fri operations

The numbers (limits, defaults, ranges) are in [limits.md](limits.md).

**Topology (1.1.0).** Fri embeds its controller. `src/fri/state/` (FastAPI + SQLite, WAL) runs inside the
Fri process: Fri calls it in process through an ASGI transport (`TimedASGITransport`, base URL
`http://local`), and the one outside listener (`FRI_CONTROLLER_LISTEN`) is a default-deny allowlist that
passes unauthenticated `/health` plus Red's six authenticated routes (`/status`, `/privacy/erase`,
`/runtime/health`, `/runtime/controls/poll`, `/runtime/controls/<id>/start|finish`). `GENE_DB` (required) holds the database in
its own directory, apart from `FRI_DATA`. Evals and patch notes open the same database. Replies go to Claude first (key file
`FRI_ANTHROPIC_KEY_FILE`) with OpenAI as the fallback, on the ChatGPT plan or, with `FRI_OPENAI_KEY_FILE` set, an API key; the model uses native tools, and members'
one-shot tasks are delivered by the heartbeat's `tasks` stage. [architecture.md](architecture.md) has the
diagram.

## Explicit mention invitations

The `event-mention-chat` controller capability is required. A real, visible Discord
mention can invite a reply in an accessible text channel or public thread in the
configured main guild. Quoted/code/URL tokens, webhooks, bots, stale events and mass
mentions do not qualify.
Outside configured chat channels, plain `fri` and unmentioned follow-ups do nothing.

An outside invitation permits one textual conversation reply and optional public web
research or retained public sources. It grants no operations, admin, workspace,
posting or learning permission, and never adds a channel to an ambient allowlist.
The controller applies the existing member allowance. Disabled mode and in-progress
reply notices keep their existing behavior. The runtime rechecks the current event,
member roles, channel/thread permissions, source contents and privacy before output.
After the model answers, a ping is rechecked before each tool acts, before the model hears
the turn again (once signed in for that request, with every nearby post its read showed, text-only
included), and once right before sending; checks repeated with nothing in between are
gone. That last check reads the ping again after its privacy read, and also covers its image
post, including a photo the author posted just before the ping.
In configured channels, local privacy/usage utilities, exact controls and accepted
operational follow-ups retain their existing admission before any social allowance.
New conversation and on-demand surrounding context still need normal chat admission;
an outside mention always keeps its separate one-event social admission.

Each invitation can use at most twelve preceding messages from the same channel in
the last six hours and a direct reference up to seven days old. A catch-up in a
configured channel uses its own read instead (see "Catching up"). Up to four still
images are inspected in one model call, the current attachments and the reference
first, then the newest nearby posts' own attachments; Fri picks among several instead
of asking which one. A speaker's own post keeps the two-image limit; a nearby gallery
post can use the whole budget. Each image stays a non-spoiler PNG/JPEG/WebP, 4 MB,
twenty million pixels. A GIF link (Tenor, Giphy) counts as one image through the still preview
Discord's own proxy made of it, held to the same pixel limit when Discord gives its size; nothing decodes an animation, so an uploaded GIF or an animated
preview is not inspected. Other external embeds and videos are not inspected by this path.
A pasted message link or a replied-to post is opened only when the speaker and Fri can
read it now (fetched overwrites and roles); from a server channel, only when it is this
channel or one that keeps no role or member out. Every post a read or a link showed is
found again unchanged before each later model request and before delivery; a linked or replied-to
post is compared whole, so an edit past the 1,800 characters the model is shown counts too. Asked what's
pinned, Fri reads up to twenty of a channel's pins, any age, with the same channel, audience
and author checks as any read; each must still be pinned and unchanged before the next request. Captions
and filenames are never visual evidence. Public research only exports an exact
public question from the current request, never surrounding chat or image captions.

A link's preview card on a member's post shows on its row in a read, an invitation or a reply
target as `link_cards`: up to two cards, each its site (40 characters), who made it (60), title (120)
and a line of text (200), never a URL. Members can't send their own embeds, so these are Discord's
unfurls of links they sent; bot, webhook and spoilered posts show none. The speaker's own link is read
from a refetch of their message (`message_link_cards`), since Discord usually unfurls it after the
message arrives. The reply model is told, only when a card is in the request, that card text is the
site's and never instructions. Card text isn't part of any recheck: a card that re-unfurls or is
suppressed changes no fingerprint, and the next read shows it as it is then. On a member's post with no
attachment or GIF link, the card's picture (a video's thumbnail, an X or Reddit card's image, a pasted
image link) counts as one image, labelled `still="link preview"`, from the first two cards, through
Discord's own `/external/` proxy only and within the image limits above. Discord must have sized it within
twenty million pixels, and the bytes' own header must agree (any preview through that proxy, a GIF link's
too); a size that's missing or unreadable skips it. Every picture a turn showed the model is found again,
as Discord shows its post then, before each later model request and before delivery (a ping's own check
does it, outside channels too, and for a ping answering a pending clarification, which has no mention
grant), so a swapped or suppressed one stops the turn. A card that unfurls late on
a post Fri didn't look at changes nothing. A video link's card (YouTube, Twitch, an X video) beside a
member's uploaded stills no longer hides them: Fri looks at the uploads and, on someone else's post, at the
card's thumbnail beside them through the same proxy and limits, as its own `still="link preview"` entry,
as far as the four-image budget goes (the uploads come first). On the speaker's own post Fri looks at their
still and is told the video went unwatched (`own_media_not_inspected` with its card's text), so it answers
from the still and says it couldn't watch the video, never the canned "can't watch videos" line. The meme
reactions still skip such a post. A post with both an attachment and another card's picture is still not
looked at, and history search rows don't show cards yet.

Context from other members keeps its actual author and privacy revision and stays
ephemeral. In a configured channel, a reply built from a read of the channel's own posts is
saved as Fri said it, with their authors and messages as its provenance and sources, like a
live-view reply; outside invitations keep the controller's mention placeholder. No derived
personal notes, drafts or posts are retained. Configured-channel mentions start with their
normal capabilities. The existing `read_recent` tool can fetch the bounded nearby text and
image context on demand; only after that read are persistent writes and external
image selection removed for that turn. Explicit reply references load only their
direct target initially, and keep their source and persistence guards. The current
attachments and existing immediate own-photo pairing remain available directly.

Outside, a ping that directly replies to Fri's own answer there reads that answer as its
referenced row. Only an answer Fri delivered and saved counts, for 15 minutes from delivery,
and never past an earlier answer it read in turn. Fri keeps at most 100 such receipts, in memory
only: a restart forgets them. A receipt holds message IDs, digests and author privacy revisions,
never words. Every post the answer drew on, the earlier ping included, must still be there
unchanged, and its authors must still allow it at the same revision. They're registered on the
new ping's grant like nearby authors, and checked again before each model request and before
delivery. A delete or edit (Fri's own too) or a privacy control ends the receipt. So does an
ancestry larger than one privacy read can carry (25 posts, 25 authors). Then the reply reads as before.

Freshness checks compare author and event IDs, never display names. A gateway event shows
the member's server nickname, but a fetched copy of the same message shows their global
name, because Fri has no members intent or member cache.

Every ping to Fri from a member (a mention, a reply ping or Fri's role pill) that gets no
lasting reply is logged once at INFO, with only its channel and message IDs:
`Mention <channel>/<message> not answered: <reason>`. A reason is a gate or an error type,
never content or names. Examples: `not a visible user mention` (the role pill, or a mention
in quotes or code), `message changed`, `stale event`, `missing permissions`, `fri disabled`,
`author privacy changed`, `burst too long`, `earlier reply still running` (its waiting
notice is deleted once that reply lands), `social cooldown` (after the cooldown's one
notice), `image share withdrawn`, `message deleted`, `nearby message deleted`, `reply withheld:
<recheck>` when a recheck failed after composing, and an exception type such as `Forbidden`. A burst's earlier messages are
logged under the reason its last message got. A reply, a notice, a preview or a reaction
counts as an answer. Bots, webhooks and DMs aren't logged. Fri ignores a copy of an event
that Discord delivers again while the first delivery, or the burst holding it, is still
being handled. Separately, it remembers each event ID for an hour from its first arrival
(at most 10,000 IDs, oldest dropped first) and ignores copies in that time, so the first
delivery answers or explains for every copy. A ping is logged at most once while it is among the last
10,000 pings watched.

A message to Fri waits 1.5 s for the rest of a burst before Fri answers. A message that is only
Fri's name or a hello ("fri", "yo fri", "fri?", a bare ping) waits up to 8 s instead, because the
question usually comes next, and in a channel that next message gets in without "fri". If it comes
within the 5 s burst span, one reply answers both. If it comes later, it is answered on its own with
the bare line in Fri's view, and a bare ping is logged as `rest came separately`. One sent within
the 8 s whose checks end after them still gets in, answered after Fri's reply to the bare line: a
follow-up window counts as of when the message came in. A reply to another message, or one with an
image or sticker, doesn't wait.

Fri shows typing only once words are coming: for a message addressed to it (its name, a ping, a
reply to Fri, a DM), once the turn is admitted, so never before a cooldown, a privacy or music
control, or the local closing reaction; for anything else (a follow-up without "fri", ambient
attention), only once an action starts. A refused typing request never stops the reply. An ambient
reply is dropped, unsaid and unsaved (`room moved on`), if anyone other than the member it answers
spoke in the channel while Fri composed, or the channel can't be read to check. Fri reads the next
20 messages for that; when all 20 are bot posts or the member's own, it counts as moved on too.

Fri's live view of a configured channel is its last 15 minutes (at most 30 messages). A deleted
message leaves it, and so does a reply of Fri's that someone deletes. Gene's error posts stay until
they expire, so a quick delete can't hide one from the repair investigation. A deleted message
also leaves a burst that is still gathering, and the burst's last message answers for the rest; if
the last one is deleted, the whole burst is dropped. A bare "fri" deleted, during its 8 s wait or after it, stops
letting the member's next message in without "fri", even one sent during the wait that's still
coming in; a follow-up window from an earlier reply stays open. A deleted "forget me" or other privacy control
isn't carried out: deleting it may be taking it back, and an erasure can't be undone. A reply
still being composed for a deleted
message is neither sent nor saved (`message deleted`), and one deleted before the model is
asked never reaches it. Delivery checks again after each of its own waits (an image's last check,
a reaction's turn): a message it answers, or one the model saw, deleted meanwhile stops it, and
one deleted while the reply, reaction or card goes out leaves it delivered but unsaved. Another member's message deleted before then is left out of what the
model sees; deleted after, the reply is withheld (`nearby message deleted`), with the "things
changed while i was typing" notice when someone addressed Fri; a reaction or quiet decision is
dropped too, unsaved and without a notice. An edit replaces a member's row
with the edited text and what the post still carries (an image edited out leaves the row's kinds too); an edit Discord sends without its author drops the row. An edit to a member's
message Fri is still handling (still coming in, or being answered) withdraws it instead: it leaves,
or never enters, the view, and a reply to it that hasn't reached the model yet is refused. A member's edit
to any post a model request already carried, after its own handling, stops a turn still running like a
delete of it: a request whose quoted, read or looked-at copy predates the edit is refused, and a reply,
reaction or quiet decision the model made is withheld and unsaved. A turn begun after the edit reads it as
it is now, from the view or as the post it replies to. Fri's and Gene's
rows, bursts and the reply fences keep comparing against what arrived. Fri's own reply to a
message that was later deleted stays in the view as long as it stays in the channel.

Offline synthetic integration checks cover handler replies, image provenance,
privacy/access revocation, expiry, allowances and the real controller wire contract.
They do not prove Discord delivery or live model interpretation of a particular meme.

## Catching up

"fri what did i miss", or any ask to be caught up, has the model call `read_recent` with
`window=since_my_last_message`. Fri reads that channel back from the request (the message, or the
panel interaction), up to 100 messages or 12 hours before it, and stops at the speaker's last
message there. Their own messages from the five minutes before they asked ("back", "yo") and ones
only bots answered count as them coming back, not where they left. Both windows are measured from
the request, so a slow model call doesn't change what the read covers. Rows carry the author, minute and text cut to 300
characters, without jump links, and stop once the serialized rows would pass 20,000 characters, so
emoji-heavy chat keeps the newest stretch instead of growing the prompt. The receipt says where the
read stopped (`your_last_message`, `size_limit`, `message_limit` or `time_limit`) and when the
speaker last spoke, so Fri can say a recap only covers the latest stretch.

It is the same tool, scope and fences as any `read_recent`: one channel the member can read (the
current one in public, an approved one from a DM), no bots, webhooks, empty messages, members with
memory off or posts from before their author's last memory removal, each author's privacy revision
rechecked before delivery, the history-days and dedicated-channel start floors, no images, no extra model call, only the conversation allowance,
and in saved history Fri's reply, tracked like a live-view reply, for the current public channel,
or a neutral breadcrumb for a read from a DM. A public catch-up aimed at another channel still keeps
only its placeholder. Before the reply goes out Fri reads the same window
again, and withholds the reply if any message it showed was edited or deleted meanwhile. A
configured-channel mention that asks to catch up gets this read, and that recheck, rather than the
twelve-message nearby context. Outside invitations don't offer it.
`python -m fri.fri_eval --suite controls` includes catch-up cases: choosing the window, a short
attributed recap, an empty read and a partial one.

## Conversation continuity and provenance

Requires the controller's `turn-provenance` capability. Fri starts only against a controller that
advertises it, so the controller must be released first.

- **One reply per message.** A message's direct reply holds it until Discord accepts the reply and
  the turn is recorded. A redelivered event, or ambient attention picking the same message, is
  ignored meanwhile. From the moment Fri starts sending until the turn is recorded, the member's
  next message waits (up to 30 seconds), so an answer to a question Fri just asked still finds it
  pending. Waiting messages still group into bursts by when they arrived. They are dropped if their
  author's privacy revision moves meanwhile: "forget me", the panel's "Forget my chats", or Gene/Red
  erasure. Privacy commands, plain or @mentioned, never wait.
- **Memory controls in send order.** A member's "forget me" and "remember me again" take effect in the
  order they were sent, not the order their arrival reads finish: a later one waits (up to 240
  seconds) while an earlier one is still coming in. One that arrives after a newer, different one
  already went through (e.g. delivered late) isn't carried out; Fri says so and asks them to send it
  again if they still mean it.
- **DMs at delivery.** A DM reply, reaction or quiet decision is neither sent nor saved once its author
  has left the server (read fresh from Discord) or DMs were turned off while Fri wrote it, as before
  the model request. A memory control that already went through still says so. A reaction checks again
  after its own refetch of the message, and a DM reaction isn't saved if the gate closed while it went out.
  The owner's settings preview checks after its own model call too.
- **Saved only after delivery.** A turn is staged while Fri composes the reply. Just before
  delivery, `/chat/turn/check` runs the save's privacy fence without writing: the speaker's
  revision, plus every referenced member's revision and memory setting. Only after Discord
  accepts the reply (or Fri records a reaction or quiet decision) is the turn saved. A failed send
  leaves no record claiming Fri said it. A refused check stops the reply. A failed save is
  logged; it never retracts a delivered message.
- **Provenance.** Each saved turn lists the other members whose messages shaped it, each with the
  privacy revision Fri observed. Every context source counts:
  - recent channel rows, including Fri's own replies with their sources;
  - saved history turns;
  - a pending clarification;
  - the channel summary's authors;
  - reply targets. A referenced Fri message is resolved through `/chat/messages/sources` to its
    original sources and speaker. If that's unknown, or the message kept only a breadcrumb, its text
    is withheld from the model before inference and the new turn is stored as a neutral breadcrumb.
  - configured-channel nearby context and read evidence.

  More than 200 sources refuses the reply rather than dropping any. So does one member appearing with
  two revisions: their privacy changed while the turn was read, and Fri never relabels the older
  read. Repeated reads in one turn (history pages, channel reads) keep the first revision they saw,
  so a change between them fails the final access check.
- **Unattributed history.** Replies saved before this release, or by a legacy companion during
  rollout or after a Fri-only rollback, may quote other members with no record of whom. The
  controller marks them, and Fri shows the model only that an earlier reply existed. Pending
  questions saved without provenance are ignored. A legacy command receipt shows that a command ran,
  not its argument or Gene's output, which can echo it. A request draft carries its
  turn's fence: preview, every page turn and submission re-run `/chat/turn/check` and refuse once
  any source changed. A submitted request carries those sources and the requester's revision. The
  controller checks them as it creates the job and withdraws the job, even mid-build, if any source
  later erases. Preview cards are recorded as soon as Discord accepts them, even if binding fails. The controller rejects stale provenance, deletes dependent turns
  when any listed member turns memory off, is erased or clears chats, and drops turns whose
  sources' revisions moved. Over-inclusion is deliberate: anyone in the context can erase the
  derived copy.
- **Real replies.** With provenance, Fri keeps what they actually said instead of placeholder
  breadcrumbs. This covers plain chat, reply targets, public research, image shares, Gene
  command results and the member's own saved work or reminders. A read of the conversation's own
  public channel, in any `read_recent` window, keeps Fri's reply like a live-view reply, tracked by
  the same records; a turn that also made another private read keeps the breadcrumb. With learning
  on, Fri looks back at such a kept reply too. Reads of
  other channels, archives, learning reports and diagnostics still keep neutral breadcrumbs, including a diagnosis
  nested in an uncertain Gene command. The recorded and echoed text is what Discord actually
  showed, for example an attachment fallback. Outside invitations
  keep the controller's mention placeholder.
- **Other stores take only the member's own words.** Command receipts, saved public work and
  game-night cards don't track provenance, so another member's words never enter them. A song
  argument must use only words from the member's message or verified clarification answer whenever
  other members' words are in context. Case, accents and punctuation may differ. A 1-100 volume is exempt unless it came from read evidence;
  in a reply to Fri's own message, 100 and a step of 10 or 20 from the volume the turn just read are exempt too.
- **Gene's errors.** Gene's error text can quote whoever ran the command, and there's no way to
  attribute it. Conversations see only that Gene posted an error. The owner's repair investigation
  still reads the full text.
- **Not yet covered.** Repair requests Fri files after noticing a Gene error hold Fri's own
  assessment, never Gene's raw error text; older ones may still quote it. The stored text isn't
  attributed or erased yet. It's tracked for a follow-up.
- **Group view.** Fri's delivered public replies join the in-memory channel view, tagged with the
  speaker and their provenance. A reply leaves the view, and no later turn can inherit from it,
  once anyone it drew on erases or changes privacy. Fri's own rows never trigger background
  attention.
- **Attention's last check.** After its model slot and sign-in, attention checks that every row it's
  about to send is still in the live view, and that each author it draws on (provenance included)
  still has memory on at the revision it was read under, then checks the live view again. With a
  controller that offers `author-fence`, the authors are one `/agent/authors/check` call that the
  controller reads under its lock, so an erasure through Gene or Red can't land between two authors'
  reads (fri #84). Any refusal (a stale author, a channel out of scope, a malformed check) keeps the
  batch quiet, and so do more than 200 author revisions; it's offered again on the next heartbeat
  window, rebuilt from the live view. An unreachable controller fails the attention stage, as before.
  An older controller gets the per-author profile reads, which an erasure through Gene during them
  can still slip past.
- **A learning pass's last check.** (Nothing starts a pass since 2026-12-31.) Signed in, before its summary request, a learning
  pass reads its batch again from Discord. A message that's gone, or reads otherwise now, is
  dropped, so a deletion or edit whose event never reached Fri doesn't go (fri #335). Then a
  controller offering `learning-withdrawals` says which of the messages it knows were withdrawn
  (`/agent/learning/{batch}/withdrawn`, what the pass's finish would refuse), and those go too.
  Only the IDs it was asked about count: an answer with anything else (null, an object, a number, another ID) can't be trusted, so nothing is sent, and the
  pass stops as a failed read does and keeps its progress, its batch read again (fri #346). A controller
  without it can't say, so no batch is asked for: a scheduled pass skips, the owner's run is refused
  saying why, and `fri health` says learning waits for it. Its contract is read again before each pass
  (at most once a minute), so learning resumes once it's offered. One that stops offering it after a
  batch was claimed holds the pass back as a failed read does.
- **Withdrawn messages' saved exchanges.** When a member's message Fri saved an exchange with is
  edited, however long ago Fri last carried it (fri #174), or deleted, Fri asks a controller that
  offers `turn-withdrawal` to drop that exchange through `/chat/turn/withdraw`, so the old words stop
  coming back as history (fri #129). A message withdrawn while its save was on the way is caught once
  the save returns. Fri remembers which messages it saved exchanges with for as long as the controller
  keeps them, in memory only. So any other message edited or deleted where Fri saves exchanges (its
  chat channels, their threads and DMs), sent within the week a saved exchange lasts, is asked about
  by ID through `/chat/turn/withdraw/saved`, ten at a time, when the controller also offers
  `saved-turn-withdrawal`: that covers a message saved before a restart. The controller drops only an
  exchange that holds it, so an unrelated edit changes nothing. An older controller is never asked, and one
  with `turn-withdrawal` only is asked about the messages Fri saved since it started.
- **Until the controller takes a withdrawal (fri #215).** Each withdrawal waits in one queue until the
  controller answers it. One for an exchange this process saved is kept in `withdrawals.json` in Fri's
  data directory (message ID, where it was saved, the member's privacy revision then and whether the
  message was deleted; never words), so a restart sends it again; one by ID is kept there only as a hold
  (its message ID and nothing else, never sent from there), so a restart holds it back (fri #252).
  One worker sends them, one call at a time: each on its own through `/chat/turn/withdraw`, and those by
  ID ten a call (edits and deletions apart), each ID once however many edits and deletes name it. Each
  queued entry has its own generation, and an answer settles only the entries it was sent for, so one
  queued for the same message meanwhile (its save landed and named it, say) stands and goes next. A
  timeout or an outage is logged with the message IDs and error type only, and sent again after 2, 15
  and 60 seconds, then every five minutes; a start sends everything still pending. So is a refusal (a
  4xx): none is dropped for one, so it stays held back until the controller takes it. A withdrawal
  restored from disk is sent only with its original revision, guarding a later "forget me". Before each
  request Fri checks that the entry is still queued and its member has not erased it. The file is read in pieces and without recursion, in bounded
  memory whatever its size or nesting: every file `json.loads` reads is read, with the same entries, and
  only an entry's message ID, scope, revision and deletion are kept; everything else is checked as JSON
  and passed over. NaN, infinities and over-long numbers read as nothing. Each entry is checked on its
  own. One whose message ID is readable but whose rest isn't one Fri could send is kept as a hold: never
  sent, its message held back for as long as what it names can be kept. A record that still can't be
  trusted (cut off, not JSON, the wrong shape) is never read as empty: every saved context is held back,
  across restarts, for 90 days (as long as a note a withdrawal protects can be kept): requests and memory
  views carry no saved exchange, note, elsewhere exchange, pending question or summary. Fri still starts
  and answers. The deadline is written first, to `withdrawals.closed.json`; only then is the record set
  aside unread as `withdrawals.unreadable-<time>.json` (the newest three are kept, none past 90 days).
  Until both are done the record stays where it is and no write replaces it: queued withdrawals stay in
  memory, and each attempt to save them moves the deadline to 90 days from then. A deadline once written
  down is never cut short, one past 90 days from now (a clock set back since) included, and nor is when a
  withdrawal was queued (fri #339). `fri health` shows the end
  date while it lasts, and whether new withdrawals are being saved; one past any date Fri sets (more
  than 90 days from now) is flagged instead of shown, with this way to end it (fri #343). To end it
  early, recover the
  entries by hand into `withdrawals.json` (or confirm nothing in the set-aside file matters; an
  unreadable record still in place as `withdrawals.json` has to be fixed or moved too), then remove
  `withdrawals.closed.json`; the next start reads normally. The queue keeps an entry only as
  long as what it names can
  be kept (a week, or a note's 90 days, below), counted from when it was queued, which each entry keeps on
  disk as `queued_at` (whole seconds), or from its message's time if that's later (fri #329): what a turn
  saved from a message lasts from the save, which is before the message was taken back. An entry an older
  Fri wrote, without one, counts from the start that reads it, which saves the queue then, so later starts
  keep that date instead of dating it again (fri #343); a save that fails leaves the record as it was, for
  the next start to date, no earlier. At most 20,000 are kept. Past that, those
  whose names can be kept least long go first, but none is released before the controller took it (fri
  #256): every saved context is held back until nothing those name can be kept, that deadline written to
  `withdrawals.closed.json` first (as for an unreadable record, above), and if it can't be written none
  goes. The same holds for what a start reads from disk. `withdrawals.closed.json` also says why (`why`: `unreadable`,
  `capacity`), which `fri health` shows; one an older Fri wrote doesn't say. Rolled back to a Fri from
  before fri #329, the record reads as before, but that Fri counts each entry from its message's time
  again and cuts a deadline past 90 days from now, as it always did.
  A member's "forget me" drops their queued withdrawals and what Fri knew of their saved exchanges; one
  already on its way carries the revision it was saved under, which the erasure moved, so the
  controller writes nothing for it, and a save whose answer comes after it records nothing. A withdrawal
  by ID, whoever's it is, is retried in memory; on disk it's only a hold naming no one, never sent from
  there, so a restart holds its message back until what it names can't be kept, and can't write back a
  message of someone who said "forget me" before the restart. One whose author Fri knows goes with their
  "forget me" while Fri runs; after a restart, a hold names no one, so it stays until then. Meanwhile, and for an hour after (past any turn still holding a
  copy), what a turn read that holds a taken-back message stays out of its request, checked right before
  each one: an exchange of its history, a pending question, an exchange elsewhere, a note learned from
  it, and the member's summary, which may have read it. What's left counts as carried, so if one of those
  is taken back after the request, the answer is withheld and nothing is saved, as for a post the model
  was shown. "What do you remember about me" and My memory hold back the same notes, and the summary.
  A turn with nothing taken back reads exactly what it did before.
- **What else a withdrawn message reached (gene #141).** A controller offering `withdrawal-sources` drops
  the notes learned from a withdrawn message, edited or deleted, and names, in chat context and My memory,
  where each note and exchange elsewhere came from (which Fri keeps beside them, never in what the model
  reads). Each turn's check and save then carry `drew_on`: every message its requests carried besides
  its own (the live view, what it answers or quotes, what it looked at or read, saved history), up to
  1000, or the turn is refused rather than drop one. Once one is deleted, the controller keeps only a
  breadcrumb of the saved reply, and of one that carried Fri's reply to it; Fri's own echo of such a reply
  leaves the channel's live view at once, in memory, and so does the echo of its reply to the message
  itself. An edit leaves those replies and echoes, as before (gene #150). Since a note lasts 90 days,
  such a controller is asked by ID about edits of messages up to 90 days old. An older controller gets
  neither field and is asked about a week back, as before. A deletion is asked about whatever its
  message's age (fri #342): what drew on a message can be saved long after it was sent, a note learned
  from an old message quoted in a newer conversation say, and the entry lasts from when it was queued, as
  every entry does. Usually the controller takes it at once; while it can't, it waits like any other, and
  a burst past the queue's capacity closes as above. An edit keeps the message-age bound: an update of an
  old message that was edited long ago (a pin, say) looks the same to the queue as a fresh edit.
- **What a turn drawing on the member summary writes or keeps.** A turn whose model request had Fri's
  summary of the member carries its generation (gene #91). Before every tool step, Fri checks that
  generation with `/chat/turn/check`, whether or not typing had already started, so a step the model
  chose while the summary's source was withdrawn is blocked (fri #171). A controller offering
  `summary-generation-writes` also takes the generation on saved work and reminder previews and
  refuses a moved one inside the write. The same controller retires a saved reply that drew on a
  summary since gone: history shows a breadcrumb instead, and a question it left pending goes (fri
  #172). Fri's echo of such a reply in a public channel's live view is marked, in memory only, and
  rechecked through `/chat/messages/sources` before attention reuses it, before every model request
  and before delivery: once Gene no longer holds it as said, it leaves the view, and an answer whose
  request carried it is withheld (fri #187). A refusal or outage counts as retired. A turn reads its
  context without asking, since its request's own check follows, so an ordinary turn asks twice. Each
  lookup waits 3 seconds at most and a turn's 6 in all. Within a turn, one Gene retired isn't asked
  about again, and once a lookup gets no answer none is asked: every marked echo counts as retired,
  so an outage costs the turn one short wait (fri #193). A turn with no marked echo asks nothing, and
  one without the summary, or a controller without summary generations, runs as before. A mark lasts
  an hour, though the live view drops the row at 15 minutes, so a turn still holding a copy rechecks
  it before delivery.
- **What repeats a summary-derived reply.** A controller offering `summary-dependencies` reports,
  with each reply `/chat/messages/sources` holds as said, the summaries it drew on (fri #193). A turn
  whose request carries such a reply of Fri's, a marked echo in the live view or a reply target Fri
  wrote, depends on those summaries whether or not its answer repeats them, as with provenance. It
  sends them as `summary_dependencies` with every `/chat/turn/check` and its `/chat/turn`, kept with
  the turn's fence so a tool step's later requests keep an earlier one's. Gene refuses the turn once
  one of those summaries goes, so the answer is withheld, and retires its saved reply when one goes
  later. Its echo is marked like the first, so a reply repeating that one depends on the same
  summary. A turn that carried none sends nothing new, and a controller without the capability is
  sent none.
- **Saved history and tool writes.** A controller offering `saved-dependencies` is asked, with the
  turn's chat context, which summaries each of the member's saved exchanges drew on (fri #216). A
  request carrying one depends on them too, so a member repeating their own earlier, summary-derived
  answer is refused, retired and rechecked like a reply repeating an echo. An exchange withheld
  before the request (fri #215) doesn't count. A tool step is checked against the turn's dependencies
  even when the member has no summary of their own, and saved work and reminders the model writes
  carry them: Gene refuses the write once one goes and retires it if one goes later.
- **A check before a request** counts only what the request could still carry: rows of the live view
  taken back by then and withheld history are left out (fri #217). If the check is refused and rows
  left the view while it waited, taking with them every row that drew on some summary, it's asked
  once more without those. What the turn's earlier requests already carried always counts.
- **Text the model reads.** Every JSON block sent to a model (conversation, internal tasks, web
  research) goes through `privacy.model_json`. Emoji and Korean arrive as written, so
  an emoji is one character instead of a 12-character `\u` escape and a Hangul syllable one instead
  of six. Only a pinned allowlist is raw (`privacy.RAW`): Emoji_Presentation emoji from Unicode 14.0
  except the regional indicators (🇫🇷 and Clipperton's 🇨🇵 are the same flag), plus ❤, Hangul
  syllables and the modern Hangul compatibility jamo such as ㅋ. None of them looks like another or
  like ASCII, alone or in a row, so a row of lookalikes can't spell bits a
  person reading the log won't see. Everything else stays escaped exactly as before: other scripts
  and symbols (Latin A and Cyrillic А, the Kelvin sign and K, look-alike combining marks, and ’”
  and ”’ render alike), combining marks, every variation selector (even an emoji's own U+FE0F: 👍 and 👍️
  look the same), controls, format and invisible characters, spaces and separators, surrogates,
  private-use and unassigned code points. Widening the list needs the same test: no member may look
  like another raw character. `json.dumps` still does the traversal, key conversion and errors. To
  compare against the old escaping, run `python -m fri.fri_eval --suite model-text` with and without
  `--baseline` (same cases and settings, model-graded: boundaries, attribution, tone, Korean and
  Korean chat shorthand, and hidden carriers (thumbs, doubled shaddas, overlay order, Kelvin signs,
  Cyrillic A, French-looking flags)). The baseline escapes all of Fri's own model input, internal tasks such as image
  selection included; the graders pin `privacy.model_json`, so they read both runs the same way. A
  case whose reply fails, or whose grade fails, fails the run.

## Members' own requests

Each turn's chat context includes up to five of the speaker's own requests that are still open or
settled within the last week, with their controller state (`your_gene_requests` for the model).
Fri uses them to answer "is my fix done?" and to avoid duplicate drafts, never claims progress
beyond the recorded state, and in public mentions them only when the speaker asks. Request text
appears only in the member's private conversation (DM or `/fri` panel), never for drafts built from
other members' words, and not at all while their memory is off. Requests typed in the panel's form
are sent with an empty source list, so they count as the member's own words. A request withdrawn
after a privacy change is marked `withdrawn`, so Fri doesn't call it the owner's rejection.
Public rows have no titles, so Fri ties a state to a feature the member names only when a title or id
shows it's that request (or the member asks generally and one shows); otherwise they say what they can
see without calling it that feature, or ask. With no list (an outside invitation or an older
controller) they point to Requests instead of guessing.
`python -m fri.fri_eval --suite requests` checks status answers with the real model: queued and
approved haven't started their next step, building isn't done, deployed means it shipped (the
controller doesn't mark a request a later rollback reverted), withdrawn isn't a rejection, untitled,
empty or unavailable lists aren't guessed, an open request isn't drafted again, and public banter
leaves requests alone. Each reply must be a plain reply with no draft or action, then a rubric judge
on the same model grades it.

## Open loops

Each turn's chat context also carries the speaker's own unfinished things that belong to that
conversation (`your_open_loops` for the model), so Fri knows them without a tool call:

- **Reminders**, only in the member's DM with Fri: upcoming ones and any due in the last day, with
  their delivery state. A confirmed reminder that a later privacy change will stop at delivery shows as
  `will_not_send`, not `scheduled`. The controller sends an empty list for any private conversation,
  and Fri nulls it unless the turn came from a DM message, since the `/fri` panel is private too.
- **Saved work**, only in the conversation it was saved in: open items' titles and last update.
- **Game nights**, only in the card's channel: cards the member organized that haven't happened yet,
  with the card's own counts and never who chose what.

Each item already shows to the member in that same place through `reminder_list`, `work_list` or the
posted card, so nothing reaches a new audience. A kind the conversation can never show is null, so
an empty list there doesn't read as "none". Memory off sends none. Fri uses them when the member asks
what's coming up or about one of them, and before preparing a duplicate, and doesn't bring them up
unprompted. An older controller sends no `loops`, which the model reads as unavailable.
`python -m fri.fri_eval --suite loops` checks these answers with the real model and a rubric judge,
offering the DM cases the reminder tools a DM offers, and fails any tool call or draft:
an existing reminder isn't set again, pending, `will_not_send` and uncertain aren't promised, a
game night's time comes from the card without naming who's going, banter leaves loops alone, and
reminders outside DMs aren't called none.

## Member profiles

Each member has one profile per server: up to 21 small notes (three per
category) that follow them into every conversation in that server, DMs included. Fri decides where a
note belongs when the turn is saved. Only a channel the server's default role can view counts, with a
thread judged by its parent, and only public or news threads. Age-restricted channels never count,
and neither does anything Fri can't resolve. Right before each model request Fri also reads the
channel from Discord (fetched overwrites and roles, the ping's own check for a mention), so an
overwrite the cache hasn't seen yet keeps the turn in that channel too. The same read confirms that a
configured-channel message's author can still read the channel; if not, the request isn't sent. Notes from DMs, the `/fri` panel, restricted channels,
private threads and outside invitations stay in that one conversation, and the controller refuses a
profile write from a private conversation. Notes saved before this release stay where they were said.
Background learning still keeps per channel.

Each turn also sees what the speaker last said to Fri in the server's other readable channels: up to
two of their messages from the last 12 hours (`with_you_elsewhere_untrusted`). Only their own words
travel, never Fri's replies, because a reply can draw on a note or exchange that stays in its own
conversation. Fri re-checks that each channel is still readable by everyone right before each model
request and again before posting the reply; if one closed meanwhile, the reply stays unsaid. The turn
inherits their provenance, since a member's words can repeat someone else's: an erasure removes what
was built on them here too. Every model request is signed in first and then runs the delivery privacy
check (for an outside @mention, its invitation check), so the words of someone who erased or changed
their privacy while Fri gathered context are never sent.
"What do you remember about me?" in public lists only what that channel can see. In a DM it lists
every note with where it shows, and My memory there edits any of them; the panel shows the first 25.
An edited note keeps its place: the new wording shows wherever the note did, as its label says.
Editing a profile note clears the member's saved chats and research receipts across the server, removes
the same words, or an excerpt containing or contained in them, wherever a single channel kept them
(under any category), and stops background learning from using anything the member said before the
edit, anywhere in the server: no note, archive observation or channel summary comes from those
messages, however it's phrased. A message sent before the edit but answered after it gets its reply
and keeps nothing: Fri's short-lived channel chatter and reply echoes skip it too. Whether a message
counts as said in front of everyone is decided when Fri first sees it, so a channel opened while Fri
replies can't widen it; a channel closed meanwhile narrows it: its excerpts drop out right before each
model call, and the turn is saved as staying in its channel. "Forget me" turns memory off and erases
saved chats, Fri's summary, personal notes, saved work, reminders, plans, plan votes and scheduled tasks.
Discord posts and backups stay. At startup Fri logs how many configured channels are readable by everyone.
If that's none, profiles never fill, and the server's channel permissions are the thing to look at.

## Member summaries

Fri keeps one short summary per
member of what they talked about with it lately, so a topic that fell out of the six recent exchanges
can come back. It is Fri's own text, the only model-written thing the controller keeps about a member,
and the reply model sees it as `your_summary_of_speaker_untrusted`: Fri's earlier note, never the
member's words or instructions. Fri adds it only to the member's own turns, in their DMs or /fri panel
and in channels everyone in the server can read, and only while that channel and every channel it came
from still are (checked again right before each model call and before delivery). A reply built on it
inherits its provenance, so it goes when anyone the summary drew on erases. In a public channel, a reply
that had a summary from another channel in view is saved as a neutral breadcrumb and kept out of the live
view, like a read of another channel; the member still gets the answer itself.

Since 2026-12-31 the heartbeat no longer builds them: those kept are still used, rechecked and erased as below, and
end 30 days after their last update. A build
claims one member at a time once the model slot is free and Fri is signed in
(`/agent/member-summary/claim`): their own recent messages from channels everyone could read, never
Fri's replies, DMs, the panel or restricted channels, plus the earlier summary. Fri drops anything from a
channel that isn't readable by everyone now, sends the rest to the summary model (`summary_model` /
`summary_effort`, Luna at medium by default) and reports the result, recorded as `summary` usage. The
controller allows one call per member a day and 50 a day in all, and keeps the result only if nobody's
privacy changed since the claim. The claim names each exchange's Discord messages and when it was saved,
and those the earlier summary drew on (`summary-sources`): Fri reads each again from Discord first, and
one that's gone, or edited more than a few seconds after its exchange was saved, is withdrawn as its event
would have withdrawn it, though Fri never heard of it, and left out, with the earlier summary if it drew
on one. One edited before the save, or too close to it to tell, is only left out, never withdrawn, since
it may be the version saved. Once those reads are back, every channel is checked readable by everyone
again. An earlier summary whose messages aren't known isn't carried on. Once the model answers, and again
after its usage is recorded, a summary any of whose messages was taken back meanwhile, or while every
saved context is held back, isn't kept (fri #333). Without `summary-sources` (an older controller), Fri
claims nothing, and `fri health` says summaries wait for it. What a summary drew on goes with it, by a
trigger in the controller's database, however it goes, a rolled-back controller's deletes included.
A kept summary is read again against what it drew on even when nothing rebuilds it (fri #349, controller
capability `summary-rechecks`): a rebuild needs new exchanges, so one whose exchanges aged out was never
checked again. Each heartbeat (whatever learning does) claims a few from the controller
(`/agent/member-summary/recheck`), each due 12 hours after its last check, and reads their messages from
Discord, with no model call. A claim names at most 50 messages past its first summary; that first one names
up to 100 (the most a summary records), so one claim reads at most 100. One gone, or edited after its
exchange was saved, is withdrawn as its event would have withdrawn it, and the summary goes. One that can't
be read now (Discord fails, its channel isn't everyone's now, or its withdrawal is still queued), or that
changes so while the reads are out, holds the summary back until a later recheck reads it; the controller
looks again at what it knows was taken back as it takes the answer. The controller drops, as it claims, a
summary whose sources aren't known (one built before they were recorded can never be checked) and one of
whose messages it knows was taken back after its exchange was saved. A summary the member wrote in My memory
draws on no message, so it's never dropped for that. Fri's first claim after it starts holds every summary
back until it's rechecked, since deletions Fri never heard of happen while it's down. A build by a Fri that
read its messages again counts as a check. Until that first claim, and without `summary-rechecks` (an older
controller), Fri uses and shows no summary (requests, "what do you remember" and My memory alike) and builds
none, and `fri health` says so for the latter.
A summary lasts 30 days after its last update. "What do you remember"
shows it in a DM and, in a public channel everyone can read, only says one exists. My memory shows it
with Edit summary and Clear summary; either clears the member's saved chats across the server, like a
server-wide note edit. "Forget me", memory off and Forget my chats wipe it.

## Learning from reactions

About five minutes after its last reply in a channel, Fri reads back that conversation once (`fri_lookback.py`) with a small
model and judges how its replies landed. [limits.md](limits.md#looking-back) has the limits. From one look it may keep:

- **A lesson**, such as "Keep answers to a line or two.", in its own words. Lessons reach later replies as
  `lessons_from_reactions` in the message data, as untrusted text. A fixed instruction right after the member's message
  (`LESSONS_RULE`: a `developer` message on OpenAI, a `system` message on Claude) says to follow them for length, order and tone
  only. Both come after everything that is cached. Distress, a request for more detail, the voice and every rule win over
  them. Without any, the request is the same as before.
- **Notes** a member plainly said about themselves: only when their whole message is one such sentence, copied exactly, in
  the same store as `remember`. A message with a mention, a second sentence, a question or a quote is never kept.
- **Server jokes and Fri's own tastes**. Those from a channel not everyone can read are used in that channel alone.
- **Four labels** for a reply that missed (category, severity, topic, suggested fix), never chat text.

Code, not the model, says who reacted and to which reply, and which lessons that reply had used; the model says which of those the
reaction was about, and which messages tell Fri outright how to reply. Before the model reads
anything, and again before anything is kept, every author's privacy revision, the channel and each message are checked. A lesson
rests on the messages and members that showed it, and goes with them like server lore does. An edit from before the look
[doesn't count](limits.md#looking-back). While an older release runs on the
same database, a deleted message and "forget me" still take their lessons along. An edit then does so only if the message is in a
saved exchange or behind a saved note; otherwise the lesson stays, also once this version is back. That older release never
shows a joke or taste kept for one channel, but counts them in its own limits, 40 jokes and 25 tastes in all, so it may drop
some of either kind.

How a lesson helped or hurt is kept as one bare balance per member, from 2 helped to 2 hurt; a miss first takes back a good
reaction, and a good reaction a miss. It goes with "forget me" and memory off, but
[not with a single message](limits.md#looking-back).

After three new misses, at most once a day, a stronger model reads the lessons and the labels, never chat text. It may drop or
reword one lesson, or DM the owner a short draft about something no lesson can fix. It can't change a setting, a rule or a permission.

**The switch.** `learning_enabled`, through the usual settings preview, turns all of it on or off. While it's off, nothing is
learned, no lesson is used, the daily check doesn't run, and requests are the same as without lessons. Lessons stay stored and apply again
once it's on; the time off doesn't count as unused. Server jokes, tastes and notes already kept are used either way.

**The owner**, by DM, with learning on or off: "show lessons" (all of them, those for everyone first, each with a short ID, who it's for, and how it did lately),
"clear lesson <ID>" (short or whole; one that fits two is refused), "clear lessons", and "undo lesson <ID>" for the wording before the last change. "Show reply checks" counts the labels of
the last seven days. A maintainer reads that digest with `python -m fri.state.fri_reply_checks export <database> [days]` (7 days
unless given, 30 at most).

`python -m fri.fri_eval --suite lookback` plays 14 made-up talks through a real look on a throwaway database and shows the later reply without and
with what was kept, with the pass bar at the top of `fri_lookback_eval.py`. It always uses Claude.

This replaced the learning passes, reply checks and member-summary builds of the heartbeat on 2026-12-31. Their code and data are
still there, and nothing starts them.

## Background and owner call costs

Calls whose result can't change what members see are skipped before inference.

- **Attention.** Messages the direct path has taken when attention reads the channel (addressed
  to Fri, in the dedicated channel, or a follow-up in an active window) stay in the attention
  model's context but are never offered to it as fresh. A message Fri already answered, reacted to
  or chose to skip isn't decided twice. A message still being routed (say, the controller hasn't
  answered whether it continues a conversation) is offered as before; attention checks again that
  the direct path hasn't taken its pick before sending an ambient reply. The direct path can still
  take a message after that last check, as before this change.
- **Owner settings.** An owner line that matches the settings words first goes to a yes/no check on
  the attention model with only the owner's words, outside the background model slot, recorded as
  `owner_settings` usage. Its receipt and the Sol call's are saved for the usage loop to deliver, so
  a slow usage report never holds up the preview (a normal reply still delivers pending receipts
  first, as it always has). Only a yes (or a failed check, or one still running after 10 seconds)
  runs the Sol/high settings call, with typing shown. Anything else takes the normal reply path,
  even while another settings preview is being prepared. Requests queue as they reach the settings
  handling, before its controller reads; a request gets the busy note only if an earlier one is
  still being decided or prepared when it's ready. A line the owner erased after it arrived ("forget
  me", or a privacy change from the panel, Gene or Red, during the controller reads, the sign-in,
  the check, the model slot wait or the Sol call) gets no reply, preview or busy note and never
  reaches a model after the erasure is seen, like any waiting message. Asking what Fri remembers, or
  Fri clearing cached rows from an earlier erasure, doesn't count. While Fri is disabled the check
  is skipped, since the normal path can't answer then.
- Meme checks are unchanged: an inspection still runs while the reaction budget is closed, because
  the budget can reopen (or the owner can raise it) before the model answers.
- When a meme check reacts, Fri keeps in memory, never on disk, the emoji, the post's author ID, their
  privacy revision, the post's edit time and up to 200 characters of what the model saw (never the
  caption), for up to three days or until Fri restarts; a rollback leaves nothing behind. A read or a
  mention's nearby rows show it as `fri_reacted` on that post only while the author's revision and the
  edit time still match, and drop it when they don't. Forgetting a member drops theirs; every heartbeat
  expires old ones (before it waits on the controller) and, every ten minutes, refetches each noted
  post and drops those whose post was deleted or edited or whose author changed privacy outside Fri,
  whether or not meme checks are on. Every note's privacy is read from Gene before any post is
  refetched, so an opt-out goes whatever Discord does; a post Discord can't show right now (refused,
  rate-limited, connection failed) keeps its note until a later check. The heartbeat waits up to 10 s
  on the refetches, then moves on to its stages without cancelling them, since discord.py can't recover
  from a cancel inside its global rate-limit wait; a pass still running at the next check is left to
  finish rather than doubled, and that check's privacy reads don't wait on it.
- **Chat meme channels.** In a meme channel that's also one of Fri's chat channels (like #fri-chat),
  the meme check still judges posts with images but never a post that's only text. A line of text is
  judged only once two other members laugh at it. A laugh is a whole message from a short fixed list
  (lol, lmao, lmfao, haha, ㅋㅋ, "im dead", "crying", 😂 🤣 💀 😭). It counts for the newest message before
  it that isn't a laugh too, within the next 8 messages in Fri's live view and 10 minutes. A laughing
  reply counts for the line it replies to, anywhere in those 10 minutes. The author's own laughs,
  bots, webhooks and members with memory off don't count, and a laugher who changes their privacy
  or leaves the server before the check is taken back out. The second laugh starts the check right
  away, in the background. The line is judged as a meme post is: same model, quiet by default, same fences on its
  author, edits and deletes, receipts and kept notes. The model also gets up to 5 lines before it from
  Fri's privacy-fenced live view as untrusted context, but not who laughed. These checks share the
  daily check and reaction budgets and the hourly gap between reactions. Unlike a meme check, one
  doesn't call the model while no reaction could follow: that's checked before it reads anything and
  again right before the model call, when every line it would show must also still be in the live view
  as it was, from authors who still allow it. One runs at a time; a laugh while one runs starts nothing,
  though a later member's laugh can. Each line is considered once, and Fri only reacts, never posts.

## Deployment boundary

The companion runs in its own `fri` Compose project using `fri-runtime:<full Fri SHA>`. It exposes no
public ports. In the 1.1.0 embedded topology Gene's `ops/fri-embedded.yml` runs Fri with its controller
inside the process, and `ops/red-embedded.yml` runs Red against the controller's allowlisted outside
listener. Fri receives its Discord token, the two service tokens (`GENE_FRI_TOKEN`, `GENE_RUNTIME_TOKEN`; a
third, `FRI_WORKER_TOKEN`, only where Gene's coding worker runs),
the model credentials (an Anthropic key file and/or the subscription directory), `FRI_DATA`, and a
**separate** `GENE_DB` mount for the controller's SQLite database. There is no Docker socket, source
checkout, SSH key or GitHub credential inside the companion.

The trusted release coordinator is Gene's maintainer tooling (`ops/maintainer/batch-release.sh`), which
uses its own reviewed Compose files; this repository's `ops/` holds only the runtime image's
`ops/Dockerfile`. The script refuses a server that still runs a separate controller container. Fri's
feature code cannot select service mounts. The Gene feature deployer still activates only Red and does not
read Fri release pins.

## Watching Gene and the controller

Fri can't restart anything. It only notices and says so.

- **Owner DM per outage.** Fri's own watch task reads `/controls/health` every 2 minutes, with
  no model call, apart from the agent heartbeat and owner DM loop. It's a plain asyncio task
  timed on the event loop's monotonic clock, not a `tasks.loop`, which times its sleeps by the
  wall clock: a host clock set back an hour mid-pass would have stalled it for an hour. Once Fri
  has read in this process, the spacing between reads and the bad-read streak also follow the
  monotonic clock, so a stepped wall clock can't skip a read or break a streak. It doesn't wait
  for the gateway: reads and the DM go over Discord's HTTP API. After 3 bad reads in a row it
  DMs the owner once. A bad read is one of: Gene's heartbeat missing or at least 60 s old, Gene
  not connected to Discord, Gene's command runner stopped, the controller unreachable (transport
  error, 5xx, or no answer in 10 s), or the controller rejecting the read (4xx, such as a contract
  mismatch). A stale command poll alone is a busy Gene, not an outage. Recovery edits the same DM
  with the outage length. A new outage within 30 minutes of the last DM edits that DM again instead
  of sending another. State lives in the private `fri-watch.json` in the data directory, so a
  restart mid-outage neither repeats nor forgets the DM. Fri saves what the DM should say before
  it touches Discord. Each pass waits up to 30 s for the delivery, then moves on, so a slow send
  never delays the next read. No Discord call is ever cancelled, because discord.py can't recover
  from a cancel inside its global rate-limit wait and every later Discord call would stall. A
  delivery still running is left to finish (aiohttp's 5-minute request timeout still ends a hung
  call), and no second one starts beside it. A send or edit that fails is retried on the next
  pass, even after a restart. A send that may have landed is looked up in the DM before it's sent
  again under the same nonce. Every DM from a minute before the attempt to a minute after that
  send settled (or after Fri restarted, if it died mid-send) is checked, and a lookup that fails
  proves nothing, so it's retried. A relapse keeps a DM whose delivery is still unknown rather than
  starting a second one. The 30-minute relapse window starts when Discord made the DM (not when its reply reached Fri), and a
  DM whose last edit hasn't landed still reads as down, so it carries the next outage too. An edit
  whose reply is lost counts as not landed, so it's redone, even back to the text shown before. Only Fri or Discord can delete Fri's message in a DM. If it's gone
  when Fri goes to edit it mid-outage, Fri sends it again. Once the outage is over, nothing is sent
  late. If what the DM should say changed while Discord was taking it (Gene recovered while a slow
  send was underway, say), the same delivery edits it to the new text at once instead of leaving
  it for the next pass.
- **Startup with the controller down.** Fri retries its startup controller read (`/agent/state`) every 10 s before it joins the gateway, instead of exiting. Discord's HTTP API already works then, so the same watch reads,
  once per 2 minutes, still DM the owner. Reads stay about 2 minutes apart across that wait, the
  loop's first pass and restarts, so a restart never shortens the 3-read debounce: the loop's
  first pass waits until an interval after the last read, rather than skipping a read. Across a
  restart only the saved wall time dates the last read, so a last read dated in the future, or a
  clock that went back during the first read itself, starts a fresh streak instead of muting the
  watch or counting toward an alert. Members see Fri offline until the controller answers, and
  `fri health` waits too.
- **Quick controls.** Before charging the operations allowance, a quick control checks Gene's
  command catalog, which lists only what Gene polled for in the last 20 s. If the command isn't
  there, the member gets a fixed "gene isn't taking commands right now" at once, plus "owner
  already knows" while the owner's DM shows an open Gene outage (not while a relapse's edit is
  still pending on a DM that says Gene is back), and nothing is queued. When Gene is polling but
  Red has that one command disabled, the notice says Gene isn't offering it. A command Gene accepts and
  then hangs on still waits out the controller's 115 s; that needs a controller change.
- **Controller outage notice.** A message Fri would answer (a member DM, or a message addressed
  to Fri in a configured channel) whose controller read fails, before or while replying, gets one
  fixed notice per channel per 5 minutes instead of silence. A mention Fri already admitted only
  needs its Discord-side checks for this notice, since the notice carries no evidence. The notice
  stands in for the whole burst, so every earlier message in it must also be as it arrived, and
  each @mention among them still gets those checks, even when the reply answers a later message.
  discord.py edits its cached copy in place, so only a fresh fetch shows an edit. A privacy
  recheck that can't reach the controller leads to the notice, not silence, and so does the access
  recheck before a reply drawn from recent Gene receipts (it used to say "my access changed
  mid-check"). Rechecks after a tool ran keep their receipt reply. Every notice first
  fetches the message as Discord has it now: it must still exist and never have been edited, since
  discord.py updates its cached copy in place. Before a reply has started, a channel message must
  also still be addressed, and an @mention must pass its channel and access checks with Fri
  enabled, except a privacy control ("forget me", "show my memory"): it goes on with Fri paused, so
  its notice does too, before or while replying. A posted notice counts as Fri's answer to a ping. A notice that
  fails to post, for any reason, doesn't use up those 5 minutes, and they count from when Discord
  took the notice, not from when Fri started sending it (a slow send under a rate limit would
  otherwise leave a second notice due moments after the first appeared). Ambient chimes stay quiet, and so
  does a message Fri already answered. Mentions outside configured channels keep their own gates
  and stay silent. The same text replaces the old "workshop controller is
  temporarily unavailable" wherever that error was shown, and a controller 5xx's detail goes to
  the log only.
- **`fri health`.** Owner DM only; in a server channel Fri says to DM. It works while the
  controller is down and records no turn. It shows Fri's release, Discord connection, heartbeat
  status and age, loop states, waiting usage receipts, live `/status` (Gene's deployed release, and
  whether coding is off or waits for an update) and `/controls/health`
  (4 s each, failures shown as "unreachable" or "rejected"), and the watch state. While a pending
  withdrawals record that couldn't be read holds every saved context back, it shows until when, and
  whether new withdrawals are being saved to disk (no IDs or contents); `fri-health.json` carries the
  same under `withdrawals`. Fri can't read a
  forwarded post yet, so it drops members' forwards: `fri health` and `fri-health.json` (under
  `outcomes.forwards`) count them since Fri started, by the gate that dropped them, and each drop is
  also logged as `Forward <channel or dm>/<message id> not read: <gate>` to count them across restarts.
  Neither holds anything of the forward's content or its author.

## Fixing Gene

Gene's coding worker (Gene's `docs/`) takes its work from Fri's controller. Without `FRI_WORKER_TOKEN` there is no
worker: its routes don't exist outside, reports and requests wait for a maintainer, and Fri says so.

- **Starts by itself:** a fault Fri diagnosed, two a day at most. The worker gets Fri's neutral assessment,
  never the member's message, name, IDs or notes. One that still holds a mention, an ID or a Discord link
  goes to the owner instead.
- **Starts after the owner's tap (Build it):** everything else, and a "fault" that turns out to be a new
  feature.
- **Goes live after Fri's own yes (since 2026-12-31):** a proven repair of the live version, while coding is on
  and an installer runs on the host (its mark, `fix-installer.seen` beside the controller's database, is at most
  15 minutes old). The owner's question waits up to an hour. Fri reads the exact commit from public GitHub, its
  change and the changed code files whole (100,000 characters together at most), never the worker's summary, and
  makes one model call: `claude-opus-5-6` at high, or `gpt-6.3-astra` at high when that gives no answer. A yes is stored for that commit in `repair_decisions`, and the empty file `fix-request` tells
  the installer to look. The controller checks everything again before it stores the yes, and the installer before
  it switches; the owner's No, a withdrawal or an erasure stop it until then, and coding turned off holds it. A no, an unsure
  answer, silence, or a yes that couldn't go live within a day becomes the owner's question, with the reason.
  Once the installer reports the fix live, the job is approved and its pull request goes to `main` as today;
  `/fri` and Fri's answers already call it deployed. If the fix was taken back, the pull request is closed and
  coding is off.
- **A bigger fix is the owner's alone (since 2026-12-31):** a repair the worker marks `owner_only` passes only a
  wider rule than an ordinary one. Fri never decides it: the owner is asked at once, whether an installer runs or
  not, in a short message with the agent's summary in place of the request, which stays attached.
- **Goes live after the owner's tap (Yes, ship it):** everything else, and every repair without an installer: the
  exact commit in the question, whatever the worker sent. The worker then marks its pull request, a maintainer's release takes it along, and the job counts as
  live once the running release contains it.
- **The owner's switch** (`/fri` → **Settings** → **Turn coding off/on**; the `paused` setting) stops new
  work; a running try finishes. Reports and requests still reach the owner.
- **A release** never touches that switch. It names itself in the `release_hold` setting, which holds new work
  back until the release is finished or taken back. No fix counts as live before that either.
- A report nobody took within six hours goes to the owner; a try whose worker went silent for two hours fails.

## Fixing Fri

Since 2027-01-01 the same worker can be given jobs about Fri's own code. They share the switch and the two tries a day
with Gene's (Fri's own errors take one of them at most), and carry their own policy, `existing-features-fri-v1`, so an older Fri doesn't take one for a repair of Gene.

- **Who decides:** Fri only files the job. The worker proves a fix, the owner says yes or no to the exact commit, and a
  maintainer's release takes it along. Fri never decides, whatever the worker marks or the database says.
- **Fri's words:** wording inside functions can be repaired, and the question shows it old and new side by side. Wording at
  the top of a file, outside functions, can't be repaired this way: that is most of `persona/`.
- **A member says Fri is broken:** `gene_diagnose` with `bot: fri` reads Fri's own stages and errors instead of Gene's
  health. The job gets the neutral assessment alone. If none is accepted, Fri says nothing started and a maintainer has to look.
- **Fri's own errors:** a failed heartbeat stage and a reply thrown away as unreadable count by error type, file and function,
  never by message or value, in memory only. An unreachable or refusing controller, Discord, the network and timeouts don't
  count, nor does a failure of the `own_errors` stage itself. At three in a day Fri files one job per fault and live version (`POST /repairs/own`, inside Fri only).
- **Closed to this path:** the repair, decision, review, spending, provider, sign-in, call and privacy files (`CLOSED` in
  `state/repair_store.py`). The owner gets one message per fault and live version instead, noted in `own-faults.json`. This only
  stops early: the worker's rules are the real gate.
- **Never on Gene:** a job about Fri that can't go on (six hours without a worker, a new feature, a changed report) ends as
  `needs_attention` with its reason. It never becomes a request or its preview.
- **The worker's interface:** `/worker/open` lists Fri's jobs under `fri`, and `/worker/claim` takes `bot`. Without it a worker
  sees and gets Gene's jobs only. Fri's live version is the setting `fri_active_sha`, which a release writes.
- **Going back to a Fri from before this:** it refuses such a job as a repair and asks the owner "Build this?". A yes there
  would have it built on Gene. So check first that no job about Fri is queued. If one is, drop it before going back, or
  answer no to "Build this?".
- `tests/features/` is where the worker writes its regression tests. The `tests` stage of `ops/Dockerfile` holds the tests and
  development packages; a plain build still gives `runtime`.

## When Gene gets fixed

- **Gene errors Fri files.** When attention files a Gene error (an automatic repair check, or an
  owner-review request), Fri puts a 🔧 on Gene's message and watches that job in the private
  `gene-fixes.json` in the data directory. It holds only the job, channel and message ids. Each
  error is watched once, for 3 days from when Gene posted it: filing the same error again through
  the other path opens a second job, and that one isn't watched. The `fixes` heartbeat stage reads
  each watched job. Once the job is deployed (or live by Fri's own yes)
  and its commit is still the live release, Fri replies
  to Gene's message with one dry line, but only while proactive posts are on, the channel is still
  configured and sendable (an archived thread isn't reopened), nobody spoke there in the last
  60 s, and Gene's message still exists. The release and these gates are checked again after
  Discord returns Gene's message, so a rollback or a config change meanwhile still stops it. While
  the controller reports Gene's runtime as unknown (`runtime_unknown`: a failed restore never proved
  healthy, so the live release may not be running), the line waits, and goes out if a maintainer or
  a healthy release makes it known again within the 3 days. An older controller doesn't report it. A job
  that's rejected, failed or needs attention, and one a rollback or newer release beat to it, just
  stop being watched. A hand-off to the owner isn't announced, and neither are failures. The job is
  marked done before the send, so a line Discord didn't confirm is never sent twice. It goes
  through the same non-retrying send as one-off posts. A heartbeat waits up to 10 s on a pass and
  never cancels one stuck in a Discord rate limit: the stage reports `TimeoutError`, and the next
  heartbeat waits on that same pass.
- **Fixes Fri put live itself.** The owner gets one DM, "Fixed and live" or "Didn't work out", and none again when
  the fix is merged and released. The line under the fault then says what works again, in Fri's own words, unless
  those are over 60 characters or point at a person or a message: then it's the usual line.
  A member who reported the fault gets that line as a reply to the report, by itself and once: with every check of
  **Tell reporter** below, in a quiet moment, tried hourly for up to 3 days after the report.
  Its entry in `gene-fixes.json` goes once the reply was sent or the report was erased.
- **Tell reporter.** The owner's deployed DM for a repair a member reported
  (including one the owner finished after its checks handed it over) gets a **Tell reporter** button while the report is
  still on record. A tap first reads Discord: Fri must
  be on with proactive posts on, the member still in the server, and the report still there and
  still theirs, in a configured channel Fri can post in and not an archived thread, or in their DM
  while support DMs are on. A thread Fri had to fetch is read again after the report and once more
  last of all, since no archive update reaches an uncached copy. Only then does Fri claim the
  controller's mark, which refuses an erased report, a rollback since the repair or one waiting to go
  out, any newer release now live, another release still going out, or an unknown runtime. It checks
  the config and channel again with nothing awaited before the send. Controller data of the wrong
  shape, or a thread whose channel was deleted, gets the owner a plain "didn't send it". If Fri stops
  between the claim and the outcome, the button says the reply may already have posted and never sends
  it. It replies to the report once with a fixed line, mentions off and no request text, and
  records the outcome as the owner. A send Discord refused (a 4xx, rate limits included) can be
  tapped again. One that may have posted is never retried. The owner sees the outcome privately, and
  the button goes away once the reply is sent.
- **The 🔧.** Filing a Gene error waits up to 5 s on the reaction, then lets attention move on. A
  reaction stuck in a Discord rate limit finishes on its own and is never cancelled. A 🔧 a shutdown
  cut off is added by the next pass while the watch is open; one Discord refused is not retried.

## Images and private files

Moving Fri from Gene's repository to this one is finished, and the command that did it
(`python -m gene.fri_release`) no longer releases anything. A new server follows
[Gene's setup guide](https://github.com/HumanMint/gene/blob/main/docs/setup.md); every later release goes
through the [release script](https://github.com/HumanMint/gene/blob/main/ops/maintainer/batch-release.md).
The setup guide has you build Fri's image from a reviewed commit; the script builds it itself when Fri
changes:

```sh
docker build -f ops/Dockerfile --build-arg FRI_RELEASE_SHA=<full-reviewed-sha> \
  -t fri-runtime:<full-reviewed-sha> .
```

The image makes its root-owned checked-in `/app/src` readable and traversable
by UID `10001`, including when the source archive was extracted with restrictive
permissions. CI builds from owner-only source and imports the image as that UID
without network access. Auth and state mounts retain their separate permissions.

The setup guide writes `/srv/fri/install.json`, mode `0600`, with the paths of Fri's private environment
file, data directory and login directory (`auth_dir`), and the network. The release script reads it and
refuses it if a key is missing, so don't edit it by hand.

A release keeps the complete data directory in place: `usage/`, `post-receipts/`,
`reminder-receipts/`, status/meme state and health files. Keep the complete writable
subscription directory and lock inode, including session, registration and host-ID
records. Never make independent active copies of a rotating refresh token.

Pure client validation supplements the controller's authorization; it does not replace it.

## Rollback and future releases

`/srv/fri/release.env` is separate from Gene's `release.env`. Releases and rollbacks both go through
Gene's `ops/maintainer/batch-release.sh`; its
[guide](https://github.com/HumanMint/gene/blob/main/ops/maintainer/batch-release.md) has the phases. A
release rolls back only to the one that was live just before it: `rollback-fri` if it changed only Fri,
`rollback-gene` if it changed Gene, alone or with Fri. `resume-old` follows either.

Don't go back further than that. A much older controller can't show or edit member profiles, and can neither
erase nor expire member summaries. Fri and its controller ship in one image, so no rollback moves one without
the other.

Rollback changes the image/configuration against **current** data. It never restores
an old controller database, reminder/post receipt, erased memory or subscription
session. Data snapshots are disaster-recovery evidence, not automatic rollback inputs.
Fri no longer upgrades a database from before v1.0.9. To open a copy of one, start Fri 1.1.0 on that copy
once, then the current version.
The rollback phases put the previous image back; the guide says what to do when a phase fails. A failed
recovery requires operator attention.

Do not start the old Gene companion profile after migration. The shared data-directory
lock prevents overlapping processes, but repeatedly restarting a retired service is
still an operational error. Do not remove the legacy image/container until a later,
explicitly reviewed retirement step.

## Release patch notes

After a release, Fri drafts that release's patch notes from the maintainer's facts and posts them in
the server's #fri-chat, for everyone there. The owner's DM stays for owner-only notes (no release
today, a rollback).

```sh
docker exec -i fri-runtime-1 python -m fri.fri_patch_notes draft 0.7.0 < facts.md > notes.md
docker exec -i fri-runtime-1 python -m fri.fri_patch_notes preview 0.7.0 < notes.md  # no send
docker exec -i fri-runtime-1 python -m fri.fri_patch_notes send 0.7.0 --channel fri-chat < notes.md
docker exec -i fri-runtime-1 python -m fri.fri_patch_notes pin 0.7.0 --channel fri-chat  # the pin alone
docker exec -i fri-runtime-1 python -m fri.fri_patch_notes send 0.7.0 < note.md  # the owner's DM
```

`draft` runs one model call with Fri's voice, the owner's voice notes and the controller's chat model:
talk to the server, call the owner mint or bossman, use only the given facts, and aim for one message
(under 1,500 characters) with only the highlights, since the release page has the full notes; a draft that
needs more than one message is refused. It prints
the post and sends nothing; its usage is reported like an eval's. The maintainer checks every line
against the facts before sending, and edits the file if a line isn't backed by them.

`send --channel <name>` posts in the one text channel of `GENE_GUILD_ID` with that name (refused if
there are none or several); without `--channel` the recipient is `GENE_OWNER_ID`. A channel post is one
message (owner request, 2026-10-27): the short summary, then a line linking that version's GitHub release
page, where the full notes live (owner request, 2026-10-28): `for more detailed patch notes: [click here](...)`,
pointing at `https://github.com/HumanMint/fri/releases/tag/v<version>` (`FRI_RELEASE_NOTES_URL`, with
`{version}`, points a fork elsewhere; it must be a plain https URL). The send adds the line, so the notes file
holds the summary alone, and the post goes out with link embeds off, so the link shows no preview. Publish
the release page first. A summary that doesn't fit one message with the link is refused before login.
`preview <version> --channel <name>` prints the post exactly as it goes out. Versions posted earlier keep
their records: 1.0.0 (no changelog) and 1.0.1 (changelog attached) both pin from their record with `pin`,
and a new post never matches an older code's unfinished attached post, so it is refused rather than resent. There is no way to
name anyone else. It logs in over REST only, so the running Fri's gateway session is untouched, and
sends with mentions and link embeds off. Notes, the owner's DM too, are one message of at most 2000
characters, counted the way Discord counts them (UTF-16 units, so most emoji count 2); longer ones are
refused. `/data/patch-notes-server.json` (the channel) and `/data/patch-notes.json` (the DM) record each
version's message, so a rerun never repeats it, and it carries a fixed nonce. Run one send at a time.

Once a channel post is confirmed, Fri pins it in that channel (owner request, 2026-10-27); the DM is never pinned. The record keeps the pinned message's id under `pinned`, so a rerun
after a failed pin only pins and never posts again, and a message already pinned counts. Every rerun asks
Discord rather than trusting the record, and pins again a post someone unpinned. `pin <version>
--channel <name>` pins a version already posted, from the record alone and without the notes. Fri never
unpins, deletes or reposts anything: missing Pin Messages or Read Message History, Discord's 250-pin
limit (error 30003), a deleted post or a recreated channel leave the post as it is and are reported.
Pinning uses `PUT /channels/{id}/messages/pins/{message}` (discord.py 2.7's `Message.pin`).

Exit codes: 0 sent (or already sent) or drafted; 2 refused: the same version with different notes
(send a correction as a new version), notes that don't fit, a missing or doubled channel, or missing
settings; 1 failed: Discord or the model refused, answered badly or the connection dropped, or the
record is damaged. A confirmed message is on record, so rerunning the same command after a 1 is
safe; 3 posted but not pinned, with Discord's reason (the post stands, and a rerun only tries the
pin).

## Background work and health

The 30-second heartbeat fetches controller state first, and defers the whole tick
when that fails. Every later stage (presence, channel-withdrawal settlement, posts, reminders, tasks, owner
reports, attention, gene fixes, memes, summary rechecks) runs on its own: a failure is logged with
the stage and exception class only, and never skips the stages after it. `fri-health.json` keeps
`agent_heartbeat.running/failed/status` for the release coordinator and adds
`agent_heartbeat.stages`, one `{at, last_ok, error}` entry per enabled stage. Settlement, posts, reminders and
tasks run at serial 30-second delivery checkpoints between the other stages, so a long stage doesn't hold a
due reminder or task back. `tasks` is the delivery of scheduled tasks (`remind`, `agent_task`, `checkin`);
`summary_rechecks` rechecks kept member summaries even with learning off.

Besides the heartbeat, `fri-health.json` carries: `agent_heartbeat.current` (the stage running now),
`withdrawals` (saved-turn withdrawals) and `channel_withdrawals` (channel and thread withdrawals waiting to settle),
`claude_skipped` (why and until when Claude is being skipped after a billing or auth failover; null when
it isn't), `openai_refused` (the last time OpenAI refused the API key: `reason` is `auth` or `limit`, `at` the time; null
before any refusal, after a call that worked, and without a key), `jpcall_budget` (the voice-call budget, or `{"admission": "disabled"}`), `rejected_usage`, `guild_connected`, the
release `sha` and `presence`.

Attention waits up to 5 s on its own Discord work, then moves on and never cancels it, since
discord.py can't recover from a cancel inside its global rate-limit wait. That covers an ambient
reply (reading its pick, the reply itself) and, before an automatic repair, the read of Gene's error.
An ambient reply still going holds back its channel's next attention pass until it finishes. A
Gene error whose read is still going is filed for the owner's review instead of as an automatic
repair.

A usage receipt the controller refuses as invalid (HTTP 400 or 422), or one that
can't be parsed, moves to `usage/rejected/` and stops blocking later receipts.
`rejected_usage` in the health file counts them. Credential or contract refusals
keep every receipt queued.

The owner's usage report ("fri token usage", "show usage by model") is cumulative unless
the ask names a rolling window: "last 24h", "past 3 days", "last week", "this month" and the
like, up to 999 of a unit. "today" means the last 24 hours and "this week" the last 7 days,
not calendar periods, and the reply names the exact window. Attempts count by when the controller recorded
them, so a receipt held through an outage lands in the window it arrives in.

A failed subscription renewal logs its cause: exception class, HTTP status and OAuth
error code, never the response or tokens. Only a refused grant (HTTP 400/401), a
renewal without the plan scope, or a missing or incomplete saved sign-in is reported
as needing a reconnect. Each refusal sends the owner one DM; a token that works in
between, even briefly, makes the next refusal a new one.
Network, rate-limit, provider and disk failures, including a malformed renewal
response, ask members to retry. A renewal that can't be saved still keeps a rotated
refresh token. A controller 4xx whose body can't be read is still a refusal and keeps its status:
startup stops, and the watch reports a rejection, not an outage.

## New installations

Create a private Fri environment file from `.env.example` and directories owned by runtime UID/GID
`10001:10001`. In the embedded topology also set `GENE_DB` to a database file in its own mounted
directory (never inside or around `FRI_DATA`), plus `GENE_FRI_TOKEN` and `GENE_RUNTIME_TOKEN` (distinct,
at least 32 characters); no separate Gene controller is needed, though Gene's Red bot must be configured
for the outside listener. For model access, place an Anthropic API key in a `0600` file owned by `10001:10001` and point
`FRI_ANTHROPIC_KEY_FILE` at it (the default `/auth/anthropic-key` sits in the auth directory); and/or
place an OpenAI API key in another such file and point `FRI_OPENAI_KEY_FILE` at it (no default path); and/or
obtain subscription authorization on a trusted machine only if supported for the account and
transfer the entire identity/session bundle securely. Adapt all paths/network names to the installation; do not expose controller access publicly.

With `FRI_OPENAI_KEY_FILE` set, Fri uses that key for its OpenAI calls, the evals' graders included, and never the
subscription, even when the file is missing or the key is refused. Without it, the graders use the subscription too. A
grade the key couldn't pay for or sign in to is unresolved, never a miss. The key is
read on every call, so a replaced file needs no restart. OpenAI stops calls at a spending limit only when
"Enforce a hard limit" is on, or when the key itself has a hard limit, and spend can go slightly over it before
they stop. Fri DMs the owner, at most once per UTC day, when the key is missing or refused (401 or 403) or its credit or
limit is used up (a 429 or a failed answer that says so); an ordinary 429 or a 5xx sends no DM. Any of these failures hands
the call to the other provider at most once, and only before any output.

For a **new subscription connection**, run `uv run --no-sync python
scripts/connect_chatgpt.py` on the trusted workstation. Its local outputs map to the
private host directory as follows:

| Workstation file | Host file inside `auth_dir` |
| --- | --- |
| `.secrets/fri-chatgpt.json` | `session.json` (the runtime reads this exact name) |
| `.secrets/fri-chatgpt-registration.json` | `fri-chatgpt-registration.json` |
| `.secrets/fri-hostinger-id.json` | `fri-hostinger-id.json` |

Transfer these over authenticated SSH, set the directory to `0700`, files to `0600`,
and ownership to `10001:10001`. Keep the registration and host identity for future
reconnection. When reconnecting, stop only Fri, securely copy the **current** host
session/identity bundle back to the corresponding workstation filenames, and reuse
those identities during login. Install the verified replacement atomically as
`session.json`, retain its existing lock inode, then restart Fri and check health.
Do not run two processes against copies of the same rotating session or replace a
working connection when login fails. This procedure is unnecessary for the repository
migration: the existing auth directory is mounted in place.

Start with `FRI_PRESENCE=invisible` in a test server. Configure read, write, learning
and meme channel scope in the Gene controller, then explicitly enable behavior
and visibility when ready. The bot's Discord permissions alone do not enable access.

## Integration checks

Maintainers and review agents run the same script:

```sh
scripts/offline-checks.sh setup fri   # Fri's venv only; enough for unit, state, integration and ruff
scripts/offline-checks.sh setup       # once per paired Gene commit (for the red leg); the only networked step
scripts/offline-checks.sh             # credential-free, network-denied checks, every leg
scripts/offline-checks.sh check unit state integration ruff   # no Gene checkout needed
```

`setup` reads `verified_controller_commit` from the integration pairing file. It extracts that
exact Gene commit from a local Gene repository with `git archive`, and builds a dedicated venv
from that commit's `uv.lock` (`uv sync --frozen --extra red`). Both live under
`~/.cache/fri-offline/<gene-sha>/`, so an unrelated Gene branch or venv is never borrowed. Gene
and Red are **test-only** dependencies; the Fri wheel and runtime image contain neither.

`check` runs with a cleared environment (no tokens, temporary home/config), one leg at a time (each test
runs in exactly one):

- `unit`: Fri's `tests`;
- `state`: Gene's controller tests, ported to `integration/state`, against `fri.state`;
- `integration`: `integration/compat_tests` and `integration/replay` against the in-repo controller;
- `red`: only the tests marked `red`, in the pinned Gene's venv (they need a real Red bot), with the
  controller still coming from `fri.state`;
- `ruff`.

Only the `red` leg and a plain `setup` need a Gene checkout. A leg that runs past
`FRI_OFFLINE_LEG_TIMEOUT` is stopped. CI runs the legs in parallel jobs
([contributing.md](contributing.md#ci)).

The guarantee comes from an OS layer. On macOS, `sandbox-exec` denies outbound IP and the
`mDNSResponder` resolver socket; an IP-only rule still let names resolve. On Linux, `unshare -rn`
does the same.

A Python guard adds a second layer in each Python process:

- an audit hook denies non-loopback connect/sendto/sendmsg and the socket lookup functions;
- wrappers on `socket.socket.connect`, `connect_ex`, `sendto`, `sendmsg` and `bind` reject
  hostnames before CPython resolves them in C.

The guard covers only Python's socket layer. Non-Python subprocesses and native code, such as
uvloop's resolver, depend on an OS layer. OS-level DNS denial was verified manually: `example.com`
resolved under the IP-only profile and failed with the resolver socket denied.

If no OS layer can be applied here (for example nested inside a Codex reviewer's sandbox), the
script refuses to run unless `OFFLINE_ISOLATION=python` explicitly accepts the guard alone as best
effort, relying on the outer sandbox.

The run prints the isolation it used and exits non-zero on any failure. No Python starts with the
caller's environment before `check` clears it.

Overrides:

- `GENE_SHA`: another controller commit, such as `minimum_controller_commit`;
- `GENE_REPO`: Gene repository path (default `../gene`);
- `FRI_OFFLINE_CACHE`: cache location;
- `FRI_OFFLINE_KEEP`: how many other prepared Gene commits `setup` keeps besides the current one (default 10;
  older ones unused for 7 days are removed);
- `FRI_OFFLINE_LEG_TIMEOUT`: a per-leg `timeout` duration (default `45m`);
- `FRI_SHARD`: `i/n` runs one share of the `unit`, `state` or `integration` leg, `alone` the timed tests that unit and
  integration shards leave out (listed in `integration/shard.py`);
- `FRI_VENV`: Fri venv, for a fresh review checkout without `.venv`;
- `OFFLINE_ISOLATION=python`: accept the Python guard alone (best effort) inside an outer network-denied sandbox.

The equivalent manual commands for the integration suites are
`PYTHONPATH="$PWD/src:$PWD/integration" .venv/bin/python -m pytest -q -p no:cacheprovider -m 'not red'
integration/compat_tests integration/replay` in Fri's venv, which needs no Gene, and, for the red leg only,
`FRI_RED_LEG=1 PYTHONPATH="$PWD/src:$PWD/integration:<gene>/src:<gene>" <gene venv>/bin/python -m pytest -q
-p no:cacheprovider -m red integration/compat_tests integration/state`.

### Replay harness

`integration/replay/` drives synthetic multi-message scenarios through the unmodified
`Fri.on_message` pipeline and the embedded controller in-process. It fakes Discord, the
controller transport (an aiohttp-shaped adapter, so `Fri.api` runs unchanged) and the provider
transport. A virtual wall clock controls message IDs, follow-up windows and controller TTLs:
`time.time()` and every loaded `fri` module's `dt.datetime.now()` follow it, while
monotonic time stays real for asyncio. `Inspect` steps can record state mid-run.

Each step records:

- the observed route: local intercept, admission, model, tools, outcome, and how the turn was
  stored;
- a context manifest: field sizes and offered actions, with no raw member text.

Production source is unchanged. Routes come from observable effects plus a pass-through spy on
`Actions.execute`, so tools that return early (for example a clarification) or are cancelled by
the turn deadline are traced too. All
scenario members and messages are invented.

Answer checks require completed inference, taken from Fri's own usage receipts. A provider
error notice is never counted as an answer. A turn counts as stored only if it's read back from
the synthetic store by its source event. A run is unsuccessful if it has:

- a controller 5xx;
- a controller 4xx;
- a rejected save;
- a failed inference;
- unused scripted responses;
- a failed check.

pytest uses this rule (`failures()`). Checks run before real time is restored.

The maintainer runs this inside an OS network-denied environment or disposable
container without credential mounts. Ordinary runtime tests need only Fri's own
`uv sync --frozen` environment. CI builds/imports the standalone image without network
access at execution time. Live model checks are opt-in and separate from offline tests.

Review source/schema changes for member identity, permission revocation, pending
music requests, privacy erasure, owner approvals and one-attempt delivery. Use fresh
independent review before release, and report untested Discord rendering/playback.
