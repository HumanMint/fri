"""Service-authenticated social capabilities with controller-side event fences."""

from typing import Annotated, Literal

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field

from .api import SummaryDependency
from .fri_context import ChatSource
from .fri_social_store import Social
from .fri_workspace_api import Scope


class Event(Scope):
    source: ChatSource
    revision: int = Field(ge=0)


class Reminder(Event):
    body: str = Field(min_length=1, max_length=1000)
    local_time: str = Field(min_length=16, max_length=19)
    timezone: str = Field(min_length=1, max_length=80)
    # As for saved work: refused once the member summary the turn drew on has moved (fri #171), or one it may repeat
    # (fri #216), which the reminder also keeps.
    summary_generation: int | None = Field(default=None, ge=0)
    summary_dependencies: Annotated[list[SummaryDependency], Field(max_length=200)] = []


class Plan(Event):
    title: str = Field(min_length=1, max_length=100)
    local_times: str = Field(min_length=33, max_length=100)
    timezone: str = Field(min_length=1, max_length=80)
    request_text: str = Field(min_length=1, max_length=4000)


class Bind(Scope):
    message_id: str = Field(pattern=r'^[0-9]{1,25}$')


class Decision(Event):
    decision: str = Field(pattern=r'^(confirm|cancel|publish|vote[0-3]|final[0-3]|going|maybe|cannot)$')
    preview_id: str = Field(default='', pattern=r'^[0-9]{0,25}$')


class Lease(BaseModel):
    model_config = ConfigDict(extra='forbid')
    lease: str = Field(pattern=r'^[a-f0-9]{32}$')


class Finish(Lease):
    state: Literal['sent', 'failed', 'uncertain']
    message_id: str = Field(default='', pattern=r'^[0-9]{0,25}$')


class TaskSchedule(Reminder):
    kind: Literal['remind', 'agent_task', 'checkin']
    body: str = Field(min_length=1, max_length=600)
    source_digest: str = Field(default='', max_length=128)
    request_text: str = Field(default='', max_length=4000)


class TaskList(Scope):
    include_recent: bool = False


class TaskCancel(Event):
    interaction: bool = False


class TaskFinish(Finish):
    state: Literal['sent', 'failed', 'uncertain', 'cancelled', 'suppressed']
    result_note: str = Field(default='', max_length=200)


def register(app, store, settings, auth, chat_scope):
    social = Social(store)

    def scope(body, kind):
        chat_scope(body)
        if body.guild_id != settings.guild_id or not body.conversation_id.startswith({'reminder': 'private:', 'task': ('public:', 'private:')}.get(kind, 'public:')):
            raise HTTPException(403, 'Personal reminders require a member DM; game-night cards require an allowed server channel.')
        return {key: getattr(body, key) for key in Scope.model_fields}

    @app.post('/social/tasks/schedule', dependencies=[auth('fri')])
    def task_schedule(body: TaskSchedule):
        return social.task_schedule(scope(body, 'task'), body.source, body.revision, body.kind, body.body, body.local_time,
                                    body.timezone, source_digest=body.source_digest, request_text=body.request_text, summary_generation=body.summary_generation,
                                    summary_dependencies=[row.model_dump() for row in body.summary_dependencies])

    @app.post('/social/tasks/list', dependencies=[auth('fri')])
    def task_list(body: TaskList):
        return social.task_list(scope(body, 'task'), include_recent=body.include_recent)

    @app.post('/social/tasks/claim', dependencies=[auth('fri')])
    def task_claim():
        return social.task_claim()

    @app.post('/social/tasks/{item}/cancel', dependencies=[auth('fri')])
    def task_cancel(item: str, body: TaskCancel):
        return social.task_cancel(item, scope(body, 'task'), body.source, body.revision, interaction=body.interaction)

    @app.post('/social/tasks/{item}/ready', dependencies=[auth('fri')])
    def task_ready(item: str, body: Lease):
        return social.task_ready(item, body.lease)

    @app.post('/social/tasks/{item}/sending', dependencies=[auth('fri')])
    def task_sending(item: str, body: Lease):
        return social.task_sending(item, body.lease)

    @app.post('/social/tasks/{item}/finish', dependencies=[auth('fri')])
    def task_finish(item: str, body: TaskFinish):
        return social.task_finish(item, **body.model_dump())

    @app.post('/social/reminders/prepare', dependencies=[auth('fri')])
    def reminder_prepare(body: Reminder):
        return social.reminder_prepare(scope(body, 'reminder'), body.source, body.revision, body.body, body.local_time,
                                       body.timezone, summary_generation=body.summary_generation,
                                       summary_dependencies=[row.model_dump() for row in body.summary_dependencies])

    @app.post('/social/reminders/list', dependencies=[auth('fri')])
    def reminder_list(body: Scope):
        return social.reminder_list(scope(body, 'reminder'))

    @app.post('/social/reminders/{item}/read', dependencies=[auth('fri')])
    def reminder_read(item: str, body: Scope):
        return social.reminder_read(item, scope(body, 'reminder'))

    @app.post('/social/reminders/{item}/bind', dependencies=[auth('fri')])
    def reminder_bind(item: str, body: Bind):
        social.bind('reminder', item, scope(body, 'reminder'), body.message_id)
        return {'ok': True}

    @app.post('/social/reminders/{item}/decide', dependencies=[auth('fri')])
    def reminder_decide(item: str, body: Decision):
        return social.reminder_decide(item, scope(body, 'reminder'), body.source, body.revision, body.decision, body.preview_id)

    @app.post('/social/reminders/claim', dependencies=[auth('fri')])
    def reminder_claim():
        return social.reminder_claim()

    @app.post('/social/reminders/{item}/sending', dependencies=[auth('fri')])
    def reminder_sending(item: str, body: Lease):
        return social.reminder_sending(item, body.lease)

    @app.post('/social/reminders/{item}/finish', dependencies=[auth('fri')])
    def reminder_finish(item: str, body: Finish):
        return social.reminder_finish(item, **body.model_dump())

    @app.post('/social/plans/prepare', dependencies=[auth('fri')])
    def plan_prepare(body: Plan):
        return social.plan_prepare(scope(body, 'plan'), body.source, body.revision, body.title, body.local_times, body.timezone, body.request_text)

    @app.post('/social/plans/{item}/read', dependencies=[auth('fri')])
    def plan_read(item: str, body: Scope):
        with store.connection() as db:
            social.prune(db)
            return social.plan_row(db, item, scope(body, 'plan'))

    @app.post('/social/plans/{item}/bind', dependencies=[auth('fri')])
    def plan_bind(item: str, body: Bind):
        social.bind('plan', item, scope(body, 'plan'), body.message_id)
        return {'ok': True}

    @app.post('/social/plans/{item}/decide', dependencies=[auth('fri')])
    def plan_decide(item: str, body: Decision):
        return social.plan_decide(item, scope(body, 'plan'), body.source, body.revision, body.decision, body.preview_id)
