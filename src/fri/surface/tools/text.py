"""Tool texts E owns. Importing this registers nothing."""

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
                 'bot="gene"; bot="fri" when they say you yourself are broken. '
                 'Luna triages; Sol high diagnoses. Existing-feature faults may enter the owner-authorized '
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
SCHEDULE_TASK = ('Schedule ONE future one-shot back to this conversation, only when asked, scheduled at once with no Confirm button. '
            'task_kind: remind (the text, as written), agent_task (a small job at that time: at most two public web or recent-channel reads, then one reply; nothing else) '
            'or checkin (one short friendly follow-up, 30 minutes to 14 days out, skipped if the channel moved on). '
            'Resolve natural dates against utc_now. local_time=YYYY-MM-DDTHH:MM (24-hour), timezone=explicit IANA zone '
            'or labeled server_default_timezone. Ask ONE brief question for ambiguous AM/PM or genuinely missing details. '
            'body is the text or the job, max 600 characters (200 for a checkin), no secrets or role pings; due in 1 minute–30 days. '
            'No recurring jobs, other-member DMs or tools/code/music at wake. '
            'DST repeated/nonexistent local times require clarification or explicit UTC.')
LIST_TASKS = ('List this member’s scheduled reminders, tasks and check-ins from here, with exact IDs and states. '
            'include_recent=true also shows ones that just finished.')
CANCEL_TASK = ('Cancel a scheduled task only when this member explicitly asks. First list to get its exact task_id; never guess.')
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
SERVER_LOOK = ('Read the server setup fresh from Discord when asked about channels, categories, roles or how the server is set up. '
               'In the owner DM: all they can see, with who sees what, role rights and settings. Elsewhere: only what everyone can see, so '
               'say nothing about anything hidden. These are the facts; the advice is yours. If cut is there, say what was left out. '
               'Give at most three points, the worst first, then offer the rest.')
OPEN_THREAD = ('Open one public thread on the member\'s current message, only when that message clearly asks for a thread. '
               'title: up to 100 characters.')
MAKE_POLL = ('Post one poll in this channel, only when the member\'s current message clearly asks for a poll. '
             'question: up to 300 characters. answers: 2 to 10, one per line, each up to 55 characters. '
             'hours: 1 to 768, 24 unless they say. multiple: true only if they want several picks.')
PIN_MESSAGE = ('Pin the post the member replied to, or one in this channel they linked, only when their current message clearly '
               'asks to pin it. No unpinning.')
