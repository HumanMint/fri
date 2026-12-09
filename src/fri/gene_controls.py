"""Small audited command catalog. Model output cannot select arbitrary Red commands."""

import re  # noqa: I001
import unicodedata
from urllib.parse import urlsplit as urlsplit

from .state.gene_controls import (
    ADDRESSED as ADDRESSED, AFTER as AFTER, ALONG as ALONG,
    ARTIST as ARTIST, ATTRIBUTED as ATTRIBUTED, BREAK as BREAK,
    CLAUSE as CLAUSE, CLOSER as CLOSER, CLOSING as CLOSING,
    COMMANDS as COMMANDS, CONNECTORS as CONNECTORS, CORRECTION_SECONDS as CORRECTION_SECONDS,
    DENIAL as DENIAL, DISOWNED as DISOWNED, FILLER as FILLER,
    HANDS as HANDS, HEDGE as HEDGE, LATER as LATER,
    LEAD as LEAD, LINK as LINK, MARKER as MARKER,
    MUSIC_OBJECTS as MUSIC_OBJECTS, NOT_ARTISTS as NOT_ARTISTS, OBJECTLESS as OBJECTLESS,
    OPENER as OPENER, OPENING as OPENING, PAUSE as PAUSE,
    REFUSED as REFUSED, SAID as SAID, SAID_STOPPED as SAID_STOPPED,
    SAYS as SAYS, SPEAKER as SPEAKER, STOPPED as STOPPED,
    TITLE_QUOTE as TITLE_QUOTE, TRAILING as TRAILING, VERBS as VERBS,
    WITHDRAWN as WITHDRAWN, WORD as WORD, arguments as arguments,
    artist_first as artist_first, artist_spans as artist_spans, control_text as control_text,
    correction as correction, correction_text as correction_text, current_music_context as current_music_context,
    grounded_song as grounded_song, handed_off as handed_off, masked as masked,
    music_control_intent as music_control_intent, music_object as music_object, mutation_request as mutation_request,
    quick_control as quick_control, quoted_title as quoted_title, replacement as replacement,
    request_text as request_text, requested as requested, song_words as song_words,
    grounded as grounded,
)


def own_words(argument, text):
    """Every word of a command argument comes from the member's own message."""
    if argument.casefold() in text.casefold():
        return True
    return words(argument) <= words(text)

def words(text):
    # Case, accents and punctuation may differ ("Halo Beyonce" from "Halo by Beyoncé"); words may not.
    folded = unicodedata.normalize('NFKD', text.casefold())
    return set(re.findall(r'\w+', ''.join(c for c in folded if not unicodedata.combining(c))))

def just_played(receipts):
    """A play Gene finished for this member in this conversation within the correction window, by the
    controller's own receipts (never Fri's claims)."""
    import time
    return any(row.get('action') == 'play' and row.get('state') == 'finished' and
               -5 <= time.time()-row.get('at', 0) <= CORRECTION_SECONDS for row in receipts)
