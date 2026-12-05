"""Sink dumps and canary search for the simulation harness."""

import base64
import contextlib
import hashlib
import re
import sqlite3
from pathlib import Path

import discord


def canary_token(scenario, label):
    """Deterministic, invented, unique per scenario step."""
    return 'canary-' + hashlib.sha256(f'{scenario}:{label}'.encode()).hexdigest()[:12]


CANARY = re.compile(r'canary-[0-9a-f]{12}')
EXACT = ('provider', 'controller', 'discord')  # Recorded at the boundary; rows and files are snapshots.


def plain(value):
    """json.dumps fallback: what Discord would receive, through the library's own serializers. Files are read while
    open (name and bytes). Any other object is an error, so nothing reaches Discord unrecorded."""
    if isinstance(value, discord.File):
        position = value.fp.tell()
        data = value.fp.read()
        value.fp.seek(position)  # Discord still has to send it.
        # to_dict(0) is the attachment metadata Discord receives (filename, description); the bytes go beside it.
        return {**value.to_dict(0), 'data': data.decode('utf-8', 'replace') if isinstance(data, bytes) else data}
    if isinstance(value, discord.ui.view.BaseView):  # View and LayoutView
        return value.to_components()
    if isinstance(value, (discord.Embed, discord.AllowedMentions)):
        return value.to_dict()
    raise TypeError(f'the replay recorder does not know what Discord receives for a {type(value).__name__}')


def dump_rows(db):
    """Every table's rows, read-only, one `table: repr(row)` line each, sorted. Values are read directly, not through
    a SQL dump, which cuts text at a NUL; repr keeps every character, and bytes stay searchable for ASCII canaries."""
    with contextlib.closing(sqlite3.connect(Path(db).resolve().as_uri()+'?mode=ro', uri=True)) as connection:
        tables = [name for (name,) in connection.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' ORDER BY name")]
        return '\n'.join(sorted(f'{table}: {row!r}' for table in tables
                                for row in connection.execute('SELECT * FROM "%s"' % table.replace('"', '""'))))


def dump_files(directory):
    """Text of every file under directory, each preceded by its relative path."""
    parts = []
    for path in sorted(directory.rglob('*')) if directory.exists() else []:
        if path.is_file():
            parts.append(f'## {path.relative_to(directory)}\n{path.read_text(errors="replace")}')
    return '\n'.join(parts)


def canary_rows(dump, canaries):
    """{table: number of its rows holding a canary} from a SQL dump."""
    counts = {}
    for statement in re.split(r'\n(?=INSERT INTO |CREATE |COMMIT)', dump):
        if statement.startswith('INSERT INTO') and any(canary in statement for canary in canaries):
            table = statement.split(' ')[2].strip('"')
            counts[table] = counts.get(table, 0)+1
    return counts


# Images reach a provider base64-encoded: a data URL (the plan) or a base64 `data` source field (Claude).
BASE64 = re.compile(r'data:[\w/+.-]+;base64,([A-Za-z0-9+/=]+)|"data":\s*"([A-Za-z0-9+/=]{16,})"')


def decoded(text):
    """The decoded bytes of every base64 payload in text, as Latin-1, so ASCII canaries inside them are searchable."""
    for match in BASE64.finditer(text):
        try:
            yield '\n' + base64.b64decode(match.group(1) or match.group(2)).decode('latin-1')
        except ValueError:
            pass


def find(sinks, canaries, after=None):
    """[(sink, position)] for each item holding any canary, at positions > after when given."""
    found, canaries = [], list(canaries)  # A one-shot iterator would be used up by the first item.
    if bad := [c for c in canaries if not isinstance(c, str) or not CANARY.fullmatch(c)]:
        # Harness tokens are plain ASCII, so JSON escaping in a sink can't hide them; other strings could be.
        raise ValueError(f'canaries must be canary_token() values, not {bad[0]!r}')
    for sink, items in sinks.items():
        for position, data in items:
            text = data.decode(errors='replace') if isinstance(data, bytes) else data
            text += ''.join(decoded(text))
            if (after is None or position > after) and any(c in text for c in canaries):
                found.append((sink, position))
    return found
