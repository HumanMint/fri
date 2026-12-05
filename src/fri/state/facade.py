"""The state facade (I-2): the only way the agent reaches stored state. Namespaces only for now;
the methods arrive with the controller lift, one per Fri-facing route."""

from __future__ import annotations


class Chat:
    """Context, pending, turn, turn check, withdrawals, channels, message sources, research, operations."""


class Memory:
    """Notes, note edits, summary, control."""


class Agent:
    """State, settings, admit, context, authors, learning, reports, usage."""


class Requests:
    """Requests, reviews, requester notices, pause, rollback."""


class Usage:
    pass


class Models:
    pass


class Controls:
    """The Fri side of Gene controls."""


class Social:
    """Reminders, plans."""


class Workspace:
    """Work, posts, outbox."""


class Repairs:
    pass


class State:
    """One object, one namespace per domain; see I-2 in the agent-core interfaces."""

    def __init__(self) -> None:
        self.chat = Chat()
        self.memory = Memory()
        self.agent = Agent()
        self.requests = Requests()
        self.usage = Usage()
        self.models = Models()
        self.controls = Controls()
        self.social = Social()
        self.workspace = Workspace()
        self.repairs = Repairs()
