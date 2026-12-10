"""Validate offered actions and prevent repeated calls within a turn."""

import json

UNAVAILABLE = ('That step is unavailable or already ran. No action repeated.')
_TYPES = {'string': str, 'integer': int, 'boolean': bool}


class Executor:
    def __init__(self):
        self.seen = set()

    def check(self, action, offered, spec):
        fingerprint = json.dumps(action, sort_keys=True)
        if action['kind'] not in offered or fingerprint in self.seen:
            return True
        if spec is not None:
            args = {key: value for key, value in action.items() if key != 'kind'}
            if set(args) != set(spec.args):
                return True
            for name, field in spec.args.items():
                kinds = field['type'] if isinstance(field['type'], (list, tuple)) else [field['type']]
                if (not any(type(args[name]) is _TYPES[kind] for kind in kinds if kind in _TYPES)
                        or ('enum' in field and args[name] not in field['enum'])):
                    return True
        self.seen.add(fingerprint)
        return False
