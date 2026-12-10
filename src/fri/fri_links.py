"""Discord post links in Fri's replies: one goes out only if the model was shown that exact link."""

import re

URL = (r'https?://(?:[^\s/@<>]*@)?(?:(?:www|ptb|canary)\.)?discord(?:app)?\.com\.?(?::[0-9]*)?'
       r'/+channels/+(?:[0-9]{1,25}|@me)/+[0-9]{1,25}/+[0-9]{1,25}')
POST = re.compile(URL, re.I)
SPACE = '\t\n\v\f\r \xa0\u1680\u2000-\u200a\u2028\u2029\u202f\u205f\u3000\ufeff'
TAIL = r'[0-9]*(?:(?=[/?#])(?:[A-Za-z0-9\-.:/?#@!$&+,;=%]|_(?!_)|~(?!~))*[A-Za-z0-9\-/#@$&+=%])?'
LINK = re.compile(
    rf'\[(?P<label>[^\]\n]{{0,100}})\]\(\s*<?(?P<masked>{URL}[^\s>()]*)>?\s*\)'
    rf'|<(?P<angled>{URL}[^\s>]*)>'
    rf'|(?P<bare>{URL}{TAIL})',
    re.I,
)
ADDRESS = re.compile(r'https?://[^\s<>]+', re.I)
SHOWN = ('source', 'reply_target', 'message_burst', 'invited_context', 'inspected_images', 'action_result',
         'action_results')
WEB = ('web_search', 'web_refine', 'web_sources', 'image_search')
EMPTY = 'can’t link that one.'


def shown(context):
    """Every post link the model was shown as a post's source or url this call."""
    found = set()

    def walk(value, key=None):
        if isinstance(value, dict):
            if value.get('kind') in WEB and isinstance(value.get('sources'), list):
                walk([{'url': source} for source in value['sources']])
            for name, item in value.items():
                walk(item, name)
        elif isinstance(value, (list, tuple)):
            for item in value:
                walk(item, key)
        elif key in ('source', 'url') and isinstance(value, str) and POST.fullmatch(value):
            found.add(value)
    walk({key: context.get(key) for key in SHOWN})
    return found


def linked(text, start, stop):
    """Whether `text[start:stop]` contains an http(s) link."""
    return bool(ADDRESS.search(text, start, stop))


def _once(text, allowed):
    def replace(match):
        if (url := match['masked']) is not None:
            label = _once(match['label'], allowed)
            if url in allowed:
                return f'[{label}](<{url}>)' if label.strip() else f'<{url}>'
            return label
        url = match['angled'] if match['angled'] is not None else match['bare']
        return f'<{url}>' if url in allowed else ''
    return LINK.sub(replace, text)


def link_posts(reply, context, empty=EMPTY):
    """A post link the model was shown stays, as <link> so it shows no preview. Any other Discord post link
    is removed (a masked link keeps its label). Other links are left untouched."""
    if not POST.search(reply):
        return reply
    allowed = shown(context)
    result = reply
    for _ in range(8):  # Dropping one link can join surrounding text into another.
        filtered = _once(result, allowed)
        if filtered == result:
            return result if result.strip() else empty
        result = filtered
    return empty
