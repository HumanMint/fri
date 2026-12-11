"""Validate offered actions and prevent repeated calls within a turn."""

import json

from .schema import validate_args

UNAVAILABLE = ('That step is unavailable or already ran. No action repeated.')


class Executor:
    def __init__(self):
        self.seen = set()

    def check(self, action, offered, spec):
        fingerprint = json.dumps(action, sort_keys=True)
        if action['kind'] not in offered or fingerprint in self.seen:
            return True
        if spec is not None:
            try:
                validate_args(spec, {key: value for key, value in action.items() if key != 'kind'}, {'actions': offered})
            except (ValueError, KeyError, TypeError):
                return True
        self.seen.add(fingerprint)
        return False
