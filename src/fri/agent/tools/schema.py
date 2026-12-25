"""The registry's tools as each provider's native tool list, and the one check every tool call's arguments pass."""

import re
from collections.abc import Iterable
from typing import Any

STRING_CAP = 4000  # A string argument's length unless its tool's own check says less.
TYPES = {'string': str, 'integer': int, 'boolean': bool}


def ordered(names: Iterable[str]):
    """The named tools in registration order, so a prompt's tool bytes never shift between turns."""
    from .registry import TOOLS
    names = set(names)
    return [spec for name, spec in TOOLS.items() if name in names]


def claude_clean(value):
    """A nullable enum as anyOf, since null in an enum doesn't match a declared type list there. The same values are
    allowed."""
    if isinstance(value, dict) and isinstance(value.get('type'), list) and None in value.get('enum', ()):
        types = [kind for kind in value['type'] if kind != 'null']
        return {'anyOf': [{'type': 'null'}, claude_clean({**value, 'type': types[0] if len(types) == 1 else types,
                                                          'enum': [item for item in value['enum'] if item is not None]})]}
    if isinstance(value, dict):
        return {key: claude_clean(item) for key, item in value.items()}
    return [claude_clean(item) for item in value] if isinstance(value, list) else value


def claude_tools(names: Iterable[str]) -> list[dict]:
    """Anthropic tool definitions. Never strict: with a structured reply they would count toward its grammar limits."""
    return [{'name': spec.name, 'description': spec.description,
             'input_schema': {'type': 'object', 'properties': claude_clean(spec.parameters),
                              'required': list(spec.required_fields), 'additionalProperties': False}}
            for spec in ordered(names)]


def openai_tools(names: Iterable[str]) -> list[dict]:
    """Responses function tools; strict only with every field required, so a tool with optional fields still works."""
    return [{'type': 'function', 'name': spec.name, 'description': spec.description,
             'parameters': {'type': 'object', 'properties': spec.parameters, 'required': list(spec.required_fields),
                            'additionalProperties': False},
             'strict': set(spec.required_fields) == set(spec.parameters)}
            for spec in ordered(names)]


def check(schema: dict, value: Any, key: str) -> None:
    if type(value) is not TYPES[schema['type']]:  # bool is an int in Python, never in JSON Schema.
        raise ValueError(f'{key} has the wrong type')
    if 'enum' in schema and value not in schema['enum']:
        raise ValueError(f'{key} is not an allowed value')
    if isinstance(value, str) and len(value) > STRING_CAP:
        raise ValueError(f'{key} has the wrong length')


def validate_args(spec, args: dict[str, Any], context: dict) -> dict[str, Any]:
    """The arguments a tool call may carry: exactly its parameters (optional ones may be left out), each of its type,
    enum and length, then the tool's own check. Raises ValueError; returns the arguments."""
    if (not isinstance(args, dict) or set(args) - set(spec.parameters)
            or set(spec.required_fields) - set(args)):
        raise ValueError('Invalid arguments')
    for key, value in args.items():
        check(spec.parameters[key], value, key)
    if spec.validate:
        spec.validate(args, context)
    return args


def within(**rules):
    """A tool's own check of string arguments: an int is a longest length, a string a pattern the whole value must
    match, a (low, high) pair a range of integers, high excluded."""
    def run(args, context):
        for key, rule in rules.items():
            value = args[key]
            if isinstance(rule, int) and len(value) > rule:
                raise ValueError(f'{key} is too long')
            if isinstance(rule, str) and not re.fullmatch(rule, value):
                raise ValueError(f'{key} is not valid')
            if isinstance(rule, tuple) and not rule[0] <= value < rule[1]:
                raise ValueError(f'{key} is out of range')
    return run
