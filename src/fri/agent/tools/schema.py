"""The registry's tools as each provider's native tool list, and the one check every tool call's arguments pass."""

import re
from collections.abc import Iterable
from typing import Any

STRING_CAP = 4000  # A string argument's length unless its schema says less.
STRICT_UNSUPPORTED = ('maxLength', 'minLength', 'minimum', 'maximum', 'pattern')
TYPES = {'string': str, 'integer': int, 'number': (int, float), 'boolean': bool, 'array': list, 'object': dict,
         'null': type(None)}


def ordered(names: Iterable[str]):
    """The named tools in registration order, so a prompt's tool bytes never shift between turns."""
    from .registry import TOOLS
    names = set(names)
    return [spec for name, spec in TOOLS.items() if name in names]


def claude_clean(value):
    """No maxLength (validate_args still checks lengths), and a nullable enum as anyOf, since null in an enum doesn't
    match a declared type list there. The same values are allowed."""
    if isinstance(value, dict) and isinstance(value.get('type'), list) and None in value.get('enum', ()):
        types = [kind for kind in value['type'] if kind != 'null']
        return {'anyOf': [{'type': 'null'}, claude_clean({**value, 'type': types[0] if len(types) == 1 else types,
                                                          'enum': [item for item in value['enum'] if item is not None]})]}
    if isinstance(value, dict):
        return {key: claude_clean(item) for key, item in value.items() if key != 'maxLength'}
    return [claude_clean(item) for item in value] if isinstance(value, list) else value


def claude_tools(names: Iterable[str]) -> list[dict]:
    """Anthropic tool definitions. Never strict: with a structured reply they would count toward its grammar limits."""
    return [{'name': spec.name, 'description': spec.description,
             'input_schema': {'type': 'object', 'properties': claude_clean(spec.parameters),
                              'required': list(spec.required_fields), 'additionalProperties': False}}
            for spec in ordered(names)]


def openai_tools(names: Iterable[str]) -> list[dict]:
    """Responses function tools; strict only where that mode can express the whole tool (every field required, no
    keyword it lacks), so a tool with optional fields still works."""
    return [{'type': 'function', 'name': spec.name, 'description': spec.description,
             'parameters': {'type': 'object', 'properties': spec.parameters, 'required': list(spec.required_fields),
                            'additionalProperties': False},
             'strict': set(spec.required_fields) == set(spec.parameters) and all(strict_fits(p) for p in spec.parameters.values())}
            for spec in ordered(names)]


def strict_fits(value) -> bool:
    """Whether strict mode can express this schema at every depth: no unsupported keyword, and every nested object
    closed (additionalProperties false)."""
    if isinstance(value, dict):
        if any(key in value for key in STRICT_UNSUPPORTED):
            return False
        if value.get('type') == 'object' and value.get('additionalProperties') is not False:
            return False
        return all(strict_fits(item) for item in value.values())
    return all(strict_fits(item) for item in value) if isinstance(value, list) else True


def check(schema: dict, value: Any, key: str) -> None:
    kinds = schema['type'] if isinstance(schema['type'], list) else [schema['type']]
    # bool is an int in Python, never in JSON Schema.
    if not any(type(value) in (TYPES[kind] if isinstance(TYPES[kind], tuple) else (TYPES[kind],)) for kind in kinds):
        raise ValueError(f'{key} has the wrong type')
    if 'enum' in schema and value not in schema['enum']:
        raise ValueError(f'{key} is not an allowed value')
    if isinstance(value, str):
        if not schema.get('minLength', 0) <= len(value) <= schema.get('maxLength', STRING_CAP):
            raise ValueError(f'{key} has the wrong length')
        if 'pattern' in schema and not re.search(schema['pattern'], value):
            raise ValueError(f'{key} does not match its pattern')
    if type(value) in (int, float) and not schema.get('minimum', value) <= value <= schema.get('maximum', value):
        raise ValueError(f'{key} is out of range')


def validate_args(spec, args: dict[str, Any], context: dict) -> dict[str, Any]:
    """The arguments a tool call may carry: exactly its parameters (optional ones may be left out), each of its type,
    enum, length, range and pattern, then the tool's own check. Raises ValueError; returns the arguments."""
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
            if args.get(key) is None:  # Required-ness and nullability are validate_args' job.
                continue
            value = args[key]
            if isinstance(rule, int) and len(value) > rule:
                raise ValueError(f'{key} is too long')
            if isinstance(rule, str) and not re.fullmatch(rule, value):
                raise ValueError(f'{key} is not valid')
            if isinstance(rule, tuple) and not rule[0] <= value < rule[1]:
                raise ValueError(f'{key} is out of range')
    return run
