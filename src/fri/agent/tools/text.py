"""Tool texts B owns. Importing this registers nothing."""

HISTORY_SEARCH = ('Search old server messages for the current question. Choose a short natural '
                'keyword/phrase (watched, played, recommend, or a specific title), or empty query for an '
                'author/date search. author is a name/mention from the question, me, or empty. '
                'after/before are YYYY-MM-DD UTC dates or empty; before is exclusive. has is image, video, '
                'file, link or sticker for a post that carries one (a meme, a clip), else empty; up to four '
                'images found are looked at. At most two '
                '10-hit pages this turn, five excerpts each. If needed, repeat with the exact returned '
                'cursor and unchanged fields for older matches, or refine the query with cursor="". '
                'Only listed channels; public queries stay in the current channel. Ask which channel '
                'in a DM if unclear. Old bot replies are excluded; never save archive discoveries.')
HISTORY_SEARCH_DM = (' A blank channel_id searches this DM instead, once, with author, has and cursor blank, '
                     'for the past 30 days.')
WEB_SEARCH_HEAD = ('Look up current public facts with live web access and sources. '
                   'query is a short exact public question from the current message or pending web topic')
WEB_SEARCH_AGAIN = ", or the speaker's own earlier message here when they ask to look again. "
WEB_SEARCH_TAIL = ('Include what the user wants to know, not just a generic keyword. '
                   'The isolated researcher can rewrite queries.')
WEB_SEARCH = WEB_SEARCH_HEAD + '. ' + WEB_SEARCH_TAIL
WEB_SEARCH_OUTSIDE = ('Look up current public facts with sources. '
                      'query must be a short exact public question from the current message. '
                      'Never export nearby chat, captions, images, member details or private context.')
WEB_SOURCES = ('Show sources from saved public research in this conversation. '
               'query="" means latest; otherwise use an exact saved query. No new search.')
WEB_SOURCES_OUTSIDE = ('Show retained public sources in this conversation. '
                       'query="" means latest; otherwise use an exact saved query. No new search.')
WEB_REFINE = ('If the lookup did not answer the actual question, investigate further '
              'using public sources. query="". One refinement only; no private context is exported.')
PREVIEW_VOICE = ('Prepare an owner-only voice/personality settings preview. '
                 'No coding request; nothing is saved until Apply. voice_notes is the complete replacement style preference.')
LEARNING_OVERVIEW = 'Read the latest learning reports and summaries. channel_id="".'
RUN_LEARNING = 'Run one learning pass only when explicitly requested, within the existing budget. channel_id="".'
CLARIFY = ('Ask ONE necessary question and hold this request for 5 minutes. '
           'For play/volume, topic="". For web, topic is the original public QUESTION as an exact current-message excerpt. '
           'question is the short reply shown to the member. Do not ask again when their answer resolves it.')
CLARIFY_PRIVATE = ('Ask for the song or numeric volume explicitly requested in the current member message. '
                   'The harness supplies a fixed question; no referenced text may be retained. topic="".')
SEARCH_MEMORY = ('Search what you remember: past exchanges here or in channels everyone can read, the speaker\'s notes and your summary '
                 'of them. query is a few words; scope is all, turns, notes or summary. Never a DM. For this reply only: never save or post it.')
REMEMBER = ("Save one note the speaker just asked you to keep, as they wrote it in this message: copy their whole sentence after the asking words "
            'exactly, nothing added or left out; note is under 180 characters.')
FORGET = 'Remove the one saved note the speaker just asked you to forget; note is it or its exact words, category may be empty.'
