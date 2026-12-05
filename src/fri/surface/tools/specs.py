"""The Discord and Gene tools E owns, registered once (table A of E-tools.md). Bodies still run through
Actions.execute. No spec carries a 'ref' mark yet: E-5 adds them with the receipts."""

import discord

from ...agent.tools import Effect, Scope, ToolSpec, Verify, legacy_run, register
from ...fri_image_request import MAX_REQUEST
from ...privacy import clean

STRING = {'type': 'string'}
INTEGER = {'type': 'integer'}
WINDOWS = ('recent', 'since_my_last_message', 'pins')  # read_recent: a small batch, a catch-up, the pins.
READ_RECENT = ('Read one small recent batch when asked: text, what each post carries '
               '(image, gif, video, file), and a look at up to four of the newest still images. '
               'Another listed channel or thread when they ask about it. No saved personal notes.')
READ_RECENT_INVITED = ('Read up to twelve preceding same-channel messages from the last six hours '
                       'when this mention needs nearby conversation, memes or images. Looks at the image the ping '
                       'replies to or carries, else up to four of the newest nearby still images, each with its author. '
                       'Another listed channel or thread, when they ask about it, reads its latest twenty from the last week. '
                       'This read disables persistent writes and external image selection for this turn; '
                       'complete current requests need no read.')
GENE_DIAGNOSE = ('Read independent Gene heartbeat/command receipts and '
                 'investigate a reported failure. Works when Gene commands are unavailable. channel_id="". '
                 'Luna triages; Sol xhigh diagnoses. Existing-feature faults may enter the owner-authorized '
                 'verification/repair pipeline; a report alone never approves code or deployment.')
WORK_LIST = ('List your saved work in this conversation. work_id="". No private work crosses into public chat.')
WORK_READ = ('Read exact saved work by work_id, including version and status. Never guess an ID.')
WORK_SAVE = ('When asked to save/update a draft or task, persist exact text for later. '
            'New work: work_id="", version=0. Edit: first read its current version. title, body, state=open/completed/cancelled. '
            'In public, the body must be exact text from your current message, or unchanged existing work; title is derived from that text. '
            'Use DMs to compose freely. 30 items per member, 30 day retention. Saving does not schedule or authorize execution.')
CHANNEL_CAPABILITIES = ('Check actual server channel capabilities. channel_id="" lists channels. '
            'Read access, ambient replies and owner-authorized one-off posts are distinct.')
PREPARE_POST = ('Prepare a single owner DM preview of exact saved work (work_id, version, channel_id). '
            'Only after the owner asks to send/post. Nothing is sent until they click Send once. '
            'May target a permitted server text/announcement channel outside ambient reply scope. '
            'No crossposting to followers, pings, DMs to others or permission changes. Max 1900 Discord characters.')
REMINDER_PREPARE = ('Prepare a ONE-OFF personal DM reminder only when requested. '
            'Resolve natural dates against utc_now. local_time=YYYY-MM-DDTHH:MM (24-hour), timezone=explicit IANA zone '
            'or labeled server_default_timezone. Ask ONE brief question for ambiguous AM/PM or genuinely missing details. '
            'body is the reminder text, max 1000 characters; due in 1 minute–30 days. This is only a preview; a fresh '
            'Confirm button authorizes it. No recurring jobs, other-member DMs or future tools/code/music. '
            'DST repeated/nonexistent local times require clarification or explicit UTC.')
REMINDER_LIST = ('List this member’s personal DM reminders, exact IDs and delivery states. reminder_id="".')
REMINDER_CANCEL = ('Cancel a reminder only when this member explicitly asks. First list to get its exact reminder_id; never guess.')
PLAN_PREPARE = ('When asked to organize a game night or choose between times, prepare '
            'an availability/RSVP card for THIS channel. title is an exact activity excerpt from the CURRENT message, max 100 characters; ask for it if missing. local_times is 2–4 '
            'YYYY-MM-DDTHH:MM options separated by newlines, timezone is an IANA zone (or labeled server default). '
            'Ask briefly for missing times or ambiguous AM/PM. Future times only, within 30 days. '
            'The organizer must click Publish before anyone votes; authenticated members change only their own availability. '
            'Only the organizer finalizes or cancels. No pings, calendar integration or unsolicited DMs.')
IMAGE_SEARCH = ('Find and visually inspect one SFW still artwork from Danbooru/Safebooru, '
        'then attach it to this reply with its original post link. Up to three candidates. '
        'Set query="" to use the complete current image request, including all visual requirements. '
        'No private history or inferred subject. '
        'Other sites, photographs, GIFs and videos are not supported by this attachment tool. '
        'Use ordinary web_search for links from other sources; do not claim to inspect those images.')
GENE_COMMAND = ('Use an existing Gene command now, '
                'as this member with normal permissions. No owner development approval is needed. '
                'Requires an explicit current request, not an example or capability question. '
                'action is a listed command; argument is a song, numeric volume, or empty.')


async def read_recent(actions, offering):
    from ...fri_actions import CATCH_UP, PINNED, posts_in
    # A forum holds threads, not posts: its threads are listed, the forum itself isn't read.
    readable = {k: v for k, v in (await actions.channels(around=True)).items() if posts_in(v)}
    # A forum's threads can be all there is to read, so fall back to the first of those.
    default = next((k for k, v in offering.channels.items() if posts_in(v)), next(iter(readable), None))
    if default is None:
        return None

    def listed(key, channel):
        row = {'channel_id': key, 'name': clean(channel.name, 60)}
        if isinstance(channel, discord.Thread) and channel.parent:
            row['thread_in'] = clean(channel.parent.name, 60)
        return row
    offer = {'channels': [listed(k, v) for k, v in readable.items()], 'default_channel_id': default,
             'limit': 20, 'max_age_days': 7, 'description': READ_RECENT,
             'windows': {'recent': 'the read described above', 'since_my_last_message': CATCH_UP, 'pins': PINNED}}
    if actions.invitation:
        offer.update(limit=12, max_age_days=6/24, description=READ_RECENT_INVITED)
    return offer


async def image_search(actions, offering):
    from ...fri_image_share import descriptor, requested
    if (actions.agent.state.get('web_search_enabled') and actions.media_allowed and not actions.private_evidence
            and isinstance(actions.event, discord.Message) and requested(actions.message)):
        return descriptor()


def at_home(actions):
    return actions.guild == actions.fri.guild_id and isinstance(actions.event, discord.Message)


async def gene_diagnose(actions, offering):
    return {'description': GENE_DIAGNOSE} if at_home(actions) else None


async def gene_command(actions, offering):
    from ...gene_controls import COMMANDS
    if not at_home(actions):
        return None
    catalog = await actions.fri.api('GET', '/controls/catalog')
    commands = {key: COMMANDS[key][2] for key in catalog.get('actions', []) if key in COMMANDS}
    return {'commands': commands, 'description': GENE_COMMAND} if commands else None


def of(group, kind):
    """One tool's offer out of a module's available(), which builds a whole group; the group is made once per pass
    (the reminder tools share one clock reading)."""
    async def offer(actions, offering):
        if group not in offering.memo:
            from ... import fri_social, fri_workspace
            offering.memo[group] = (fri_workspace if group == 'work' else fri_social).available(actions)
        return offering.memo[group].get(kind)
    return offer


def tool(name, description, args, scope, effect, verify, offer, **flags):
    register(ToolSpec(name, description, args, scope, effect, verify, offer, **flags), legacy_run)


R, S = Effect.READ, Verify.NONE
tool('read_recent', READ_RECENT, {'channel_id': STRING, 'window': {'type': 'string', 'enum': list(WINDOWS)}},
     Scope.CHANNEL, R, S, read_recent, reads_private=True)
tool('image_search', IMAGE_SEARCH, {'query': {'type': 'string', 'maxLength': MAX_REQUEST}}, Scope.WEB,
     Effect.SEND, Verify.RECEIPT, image_search, terminal=True)
tool('gene_diagnose', GENE_DIAGNOSE, {'channel_id': STRING}, Scope.GENE, Effect.EXTERNAL, Verify.RECEIPT,
     gene_diagnose, terminal=True)
tool('gene_command', GENE_COMMAND, {'action': STRING, 'argument': STRING}, Scope.GENE, Effect.EXTERNAL,
     Verify.RECEIPT, gene_command, terminal=True)
tool('work_list', WORK_LIST, {'work_id': STRING}, Scope.OWNER, R, S, of('work', 'work_list'))
tool('work_read', WORK_READ, {'work_id': STRING}, Scope.OWNER, R, S, of('work', 'work_read'))
tool('work_save', WORK_SAVE, {'work_id': STRING, 'version': INTEGER, 'title': STRING, 'body': STRING,
                                           'state': STRING}, Scope.OWNER, Effect.WRITE_OWN, Verify.RECEIPT,
     of('work', 'work_save'))
tool('channel_capabilities', CHANNEL_CAPABILITIES, {'channel_id': STRING}, Scope.OWNER, R, S,
     of('work', 'channel_capabilities'))
tool('prepare_post', PREPARE_POST, {'work_id': STRING, 'version': INTEGER, 'channel_id': STRING},
     Scope.OWNER, Effect.PREPARE, Verify.RECEIPT, of('work', 'prepare_post'), terminal=True)
tool('reminder_prepare', REMINDER_PREPARE, {'body': STRING, 'local_time': STRING, 'timezone': STRING},
     Scope.OWN, Effect.PREPARE, Verify.RECEIPT, of('social', 'reminder_prepare'), terminal=True)
tool('reminder_list', REMINDER_LIST, {'reminder_id': STRING}, Scope.OWN, R, S,
     of('social', 'reminder_list'))
tool('reminder_cancel', REMINDER_CANCEL, {'reminder_id': STRING}, Scope.OWN, Effect.WRITE_OWN,
     Verify.RECEIPT, of('social', 'reminder_cancel'))
tool('plan_prepare', PLAN_PREPARE, {'title': STRING, 'local_times': STRING, 'timezone': STRING},
     Scope.OWN, Effect.PREPARE, Verify.RECEIPT, of('social', 'plan_prepare'), terminal=True)
