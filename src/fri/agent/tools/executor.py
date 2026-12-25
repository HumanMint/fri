"""Allow only offered actions and prevent repeated calls within a turn."""

import json

UNAVAILABLE = ('That step is unavailable or already ran. No action repeated.')


class Executor:
    def __init__(self):
        self.seen = set()

    def check(self, action, offered):
        fingerprint = json.dumps(action, sort_keys=True)
        if action['kind'] not in offered or fingerprint in self.seen:
            return True
        self.seen.add(fingerprint)
        return False
