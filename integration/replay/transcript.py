"""Transcript v1: one JSONL file per scenario run, labels only (see README.md)."""

import json
import re
from pathlib import Path

from .harness import CHANNELS, FRI, NAMES

MENTION = re.compile(r'<(@!?|#)(\d+)>')
SNOWFLAKE = re.compile(r'\d{15,}')
# Anything that looks like a workstation path or file URL; transcripts are evidence that leaves the machine.
SHA = re.compile(r'[0-9a-f]{7,40}|unknown')


class TranscriptError(ValueError):
    pass


def lines(replay, fri_sha='unknown'):
    """The transcript's JSON lines for a finished run. Raises TranscriptError rather than leak an ID."""
    scenario = replay.scenario
    names = NAMES if scenario.names is None else scenario.names
    # Threads made during the run are labelled `<parent label>/thread<n>` by the fake Discord.
    channels = {**(CHANNELS if scenario.channels is None else scenario.channels), **replay.world.thread_labels}

    def label(table, key, what):
        if key is None:
            return None
        if key not in table:
            raise TranscriptError(f'{what} {key} is not in scenario {scenario.name!r}\'s table')
        return table[key]

    def clean(text):
        def mention(match):
            kind, ident = match.group(1), int(match.group(2))
            if kind == '#':
                return '#' + label(channels, ident, 'channel')
            return '@' + ('fri' if ident == FRI else label(names, ident, 'actor'))
        text = MENTION.sub(mention, text or '')
        if SNOWFLAKE.search(text):
            raise TranscriptError(f'snowflake-sized number in scenario {scenario.name!r} text')
        return text

    if replay.mode != 'scripted':
        raise TranscriptError('only scripted runs have transcripts')
    if not SHA.fullmatch(fri_sha):
        raise TranscriptError('fri_sha must be a hex commit SHA or "unknown"')
    out = [{'transcript': 1, 'scenario': scenario.name, 'fri_sha': fri_sha, 'provider': 'scripted',
            'names': {n: n for n in names.values()}, 'channels': {n: n for n in channels.values()}}]
    checks = {check['name']: check['passed'] for check in replay.results}
    for step in replay.steps:
        route = step.route()
        sent = [{'kind': 'notice' if route['kind'] == 'notice' and d.kind == 'reply' else d.kind,
                 'channel': label(channels, d.channel, 'channel'),
                 **({'text': clean(d.text)} if d.kind == 'reply' else {'emoji': clean(d.text)}), 'failed': d.failed}
                for d in step.deliveries]
        out.append({'step': step.index, 'label': step.label, 't': step.t, 'actor': label(names, step.actor, 'actor'),
                    'channel': label(channels, step.channel, 'channel'), 'in': clean(step.text),
                    'reply_to': step.reply_to or None, 'route': route['kind'], 'outcome': route['outcome'],
                    'out': sent, 'stored': route['stored'], 'model_calls': len(step.model),
                    'tokens': step.tokens(), 'checkpoints': dict(sorted(step.checkpoints.items())),
                    'checks': checks if step is replay.steps[-1] else {}})
    # Every field but the validated SHA, not only message text: labels, names and check names too.
    if any(SNOWFLAKE.search(json.dumps({**row, 'fri_sha': ''} if i == 0 else row, ensure_ascii=False))
           for i, row in enumerate(out)):
        raise TranscriptError(f'an ID-sized number in scenario {scenario.name!r}\'s transcript')
    return [json.dumps(row, ensure_ascii=False) for row in out]


def write(replay, directory, fri_sha='unknown'):
    path = Path(directory)/f'{replay.scenario.name}.jsonl'
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text('\n'.join(lines(replay, fri_sha))+'\n', encoding='utf-8')
    return path
