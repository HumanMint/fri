"""fri_chat.SCHEMA's action union, ACTION_FIELDS and WORK_ACTIONS, generated from the registry."""

from collections.abc import Mapping

from . import registry
from .legacy import BESPOKE, WIRE


def _plain(value):
    """A frozen property back as the plain dicts and lists the wire schema is made of."""
    if isinstance(value, Mapping):
        return {key: _plain(item) for key, item in value.items()}
    return [_plain(item) for item in value] if isinstance(value, tuple) else value


def _properties(spec):
    return {key: {name: value for name, value in prop.items() if name != 'ref'}
            for key, prop in _plain(spec.args).items()}


def action_union():
    """null, then one object branch per WIRE group, from its first kind's arguments (the lint test checks they agree)."""
    specs = {spec.name: spec for spec in registry()}
    branches = []
    for group in WIRE:
        first = specs[group[0]]
        branches.append({'type': 'object',
                         'properties': {'kind': {'type': 'string', 'enum': list(group)}, **_properties(first)},
                         'required': ['kind', *first.args], 'additionalProperties': False})
    return [{'type': 'null'}, *branches]


def action_fields():
    """Each kind's own fields: the only ones a flat action keeps."""
    return {kind: set(branch['properties']) for branch in action_union()[1:]
            for kind in branch['properties']['kind']['enum']}


def work_actions():
    """The kinds whose fields parse_reply checks generically, each with its fields' types."""
    specs = {spec.name: spec for spec in registry()}
    return {kind: {key: int if prop['type'] == 'integer' else str for key, prop in specs[kind].args.items()}
            for group in WIRE for kind in group if kind not in BESPOKE}
