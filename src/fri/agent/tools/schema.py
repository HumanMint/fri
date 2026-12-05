"""fri_chat.SCHEMA's action union, ACTION_FIELDS and WORK_ACTIONS, generated from the registry."""

import copy

from . import registry
from .legacy import BESPOKE, WIRE


def _properties(spec):
    return {key: {name: value for name, value in prop.items() if name != 'ref'}
            for key, prop in copy.deepcopy(dict(spec.args)).items()}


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
    return {spec.name: {key: int if prop['type'] == 'integer' else str for key, prop in spec.args.items()}
            for spec in registry() if spec.name not in BESPOKE}
