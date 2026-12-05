"""Sink dumps and canary search for the simulation harness."""

import contextlib
import hashlib
import sqlite3


def canary_token(scenario, label):
    """Deterministic, invented, unique per scenario step."""
    return 'canary-' + hashlib.sha256(f'{scenario}:{label}'.encode()).hexdigest()[:12]


def plain(value):
    """json.dumps fallback for Discord payload objects: embeds as dicts, views as button labels."""
    if hasattr(value, 'to_dict'):
        return value.to_dict()
    if hasattr(value, 'children'):
        return [getattr(child, 'label', None) for child in value.children]
    return repr(value)


def dump_rows(db):
    """Every table's rows as SQL text, read-only."""
    with contextlib.closing(sqlite3.connect(f'file:{db}?mode=ro', uri=True)) as connection:
        return '\n'.join(connection.iterdump())


def dump_files(directory):
    """Text of every file under directory, each preceded by its relative path."""
    parts = []
    for path in sorted(directory.rglob('*')) if directory.exists() else []:
        if path.is_file():
            parts.append(f'## {path.relative_to(directory)}\n{path.read_text(errors="replace")}')
    return '\n'.join(parts)


def find(sinks, canaries, after=None):
    """[(sink, position)] for each item holding any canary, at positions > after when given."""
    found = []
    for sink, items in sinks.items():
        for position, data in items:
            text = data.decode(errors='replace') if isinstance(data, bytes) else data
            if (after is None or position > after) and any(c in text for c in canaries):
                found.append((sink, position))
    return found
