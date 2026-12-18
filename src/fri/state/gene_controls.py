"""Small audited command catalog. Model output cannot select arbitrary Red commands."""

import re
from urllib.parse import urlsplit

COMMANDS = {
    'play': ('play', 'Audio', 'Queue a song name or a YouTube URL.'),
    'pause': ('pause', 'Audio', 'Pause playback if it is playing.'),
    'resume': ('pause', 'Audio', 'Resume playback if it is paused.'),
    'skip': ('skip', 'Audio', 'Skip the current track; normal DJ/vote checks apply.'),
    'stop': ('stop', 'Audio', 'Stop music; normal DJ checks apply.'),
    'volume': ('volume', 'Audio', 'Set volume to an explicit number from 0 to 100.'),
    'queue': ('queue', 'Audio', 'Read the current track and first ten queued tracks.'),
    'now_playing': ('now', 'Audio', 'Read the current track.'),
    'status': ('gene status', 'Gene', 'Read Gene status.'),
    'version': ('gene version', 'Gene', 'Read the active release and worker model.'),
}


def arguments(action, value):
    if action not in COMMANDS or not isinstance(value, str):
        raise ValueError('That Gene command is not available through Fri')
    if action == 'play':
        if not 1 <= len(value) <= 240 or re.search(r'[\n\r<>@\\]', value):
            raise ValueError('Use a short song name or a YouTube URL')
        if '://' in value:
            url = urlsplit(value)
            if (url.scheme != 'https' or url.hostname not in {'youtube.com', 'www.youtube.com', 'music.youtube.com', 'youtu.be'}
                    or url.username or url.password or url.port not in (None, 443)):
                raise ValueError('Only song names and public YouTube URLs are supported')
        elif re.search(r'^\s*(?:(?:list )?[./~]|sc |(?i:spotify|local|file|folder):)|/\t*[./~]|(?i:search:)', value):
            raise ValueError('Local files and source prefixes cannot be selected through Fri')
    elif action == 'volume':
        if not re.fullmatch(r'\d{1,3}', value) or not 0 <= int(value) <= 100:
            raise ValueError('Choose a volume from 0 to 100')
    elif value:
        raise ValueError('This Gene action does not accept arguments')
    return value


def grounded(receipts):
    """A legacy companion's argument may quote anyone, and Red's output can echo it: show only that it ran."""
    return [r if r.get('grounded') or not r.get('argument') else
            {**r, 'argument': '[not kept]', 'result': {'done': r.get('result', {}).get('done'), 'output': '[not kept]'}}
            for r in receipts]


CORRECTION_SECONDS = 600  # How long after Gene played a song for someone they can put it right.


def control_text(text):
    text = ' '.join(text.casefold().replace('’', "'").split()).strip(' .!?')
    text = re.sub(r'^(?:(?:hey|yo)\s+)?(?:fri|<@!?\d+>)[,:]?\s+', '', text)
    return re.sub(r'^(?:(?:can|could|would) you\s+)?(?:please\s+)?', '', text)


ALIASES = {'queue': 'queue', 'show queue': 'queue', "what's queued": 'queue', 'what is queued': 'queue',
           'now playing': 'now_playing', "what's playing": 'now_playing', 'what is playing': 'now_playing',
           'status': 'status', 'gene status': 'status', 'version': 'version', 'gene version': 'version'}
MUSIC = re.compile(r'(pause|resume|unpause|skip|stop)(?: (?:the |this |current )?(music|playback|audio|song|track))?')


def quick_control(text, *, music_context=False):
    """Exact aliases only, for the zero-model path: the model reads everything else (fri_operational)."""
    text = control_text(text)
    if text in ('controls', 'music controls', 'gene controls'):
        return {'action': 'menu', 'argument': ''}
    if text in ALIASES:
        return {'action': ALIASES[text], 'argument': ''}
    if volume := re.fullmatch(r'volume (?:to )?(\d{1,3})', text):
        return {'action': 'volume', 'argument': volume[1]} if int(volume[1]) <= 100 else None
    if (match := MUSIC.fullmatch(text)) and (match[2] or music_context):
        # A bare verb needs a recent music receipt; a named object only fits its own verb ("skip song", not "skip music").
        if match[2] is None or (match[2] in ('song', 'track')) == (match[1] == 'skip'):
            return {'action': {'unpause': 'resume'}.get(match[1], match[1]), 'argument': ''}
    return None


def current_music_context(receipts):
    """Use only controller-supplied same-conversation receipts, never assistant claims."""
    import time
    return any(-5 <= time.time()-row.get('at', 0) <= 120 and
               row.get('action') in {'play', 'pause', 'resume', 'skip', 'stop', 'volume', 'queue', 'now_playing'} and
               row.get('state') in {'queued', 'claimed', 'running', 'finished', 'expired'}
               for row in receipts)
