"""Domain errors for facade methods (I-2): no HTTP status in the type's name. The runtime's callers map them."""


class ContextRefused(Exception):
    """The route refused this request; `status` is the one it answered with."""

    def __init__(self, detail, status=None):
        super().__init__(detail)
        self.status = status


class ContextUnavailable(Exception):
    """The controller failed on its side or didn't answer: nothing confirms either way."""
