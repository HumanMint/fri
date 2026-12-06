"""Reject filesystem paths before uploading synthetic replay evidence."""
import json
import re
import sys
from pathlib import Path

PATH = re.compile(r'(?<![\w/])/(?!chat/turn(?:/check)?(?:$|[@\s]))[^\s]*|(?:^|\s)[A-Za-z]:[\\/]')


def check(value):
    if isinstance(value, dict):
        for key, item in value.items():
            check(key)
            check(item)
    elif isinstance(value, list):
        for item in value:
            check(item)
    elif isinstance(value, str) and PATH.search(value):
        raise ValueError('artifact contains an absolute filesystem path')


if __name__ == '__main__':
    try:
        for name in sys.argv[1:]:
            check(json.loads(Path(name).read_text()))
    except (OSError, ValueError):
        print('Synthetic artifact check failed', file=sys.stderr)
        raise SystemExit(1)
    print('Synthetic artifact check passed')
