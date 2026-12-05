"""I-2's domain errors: a route's refusal and an uncertain outcome. The names and fields are `fri.fri_errors`'s, which
`fri.state` can't import (layering); the runtime's callers keep catching theirs until A-3b unifies the two."""


class ControllerRejected(Exception):
    """The route refused with `status` (4xx): this request was rejected."""

    def __init__(self, detail, status=None):
        super().__init__(detail)
        self.status = status


class ControllerUnavailable(Exception):
    """The controller failed on its side (5xx) or didn't answer: nothing confirms either way."""

    def __init__(self, detail, answered=False):
        super().__init__(detail)
        self.answered = answered


UNREACHABLE = 'can’t reach my memory rn, so i’m sitting this one out. try again in a few.'
