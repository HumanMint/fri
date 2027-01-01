from typing import Literal

from pydantic import BaseModel, Field

from .control_api import Scope, check_controls_scope
from .fri_context import ChatSource
from .repair_decisions import decide, shown, undecided
from .repair_policy import FRI_JOBS
from .repair_store import own, request


class Recent(Scope):
    bot: Literal['gene', 'fri'] = 'gene'


class OwnFault(BaseModel):
    user_id: str
    type: str = Field(pattern=r'^\w{1,80}$')
    file: str = Field(pattern=r'^[\w/]{1,90}\.py$')
    function: str = Field(pattern=r'^[\w<>]{1,80}$')
    count: int = Field(ge=3)


class RepairRequest(Recent):
    source: ChatSource
    revision: int = Field(ge=0)
    body: str = Field(min_length=5, max_length=5500)


class Decision(BaseModel):
    sha: str = Field(pattern=r'^[a-f0-9]{40}$')
    yes: bool
    reason: str = ''
    wrong: str = ''
    works: str = ''


def register(app, store, settings, auth):
    @app.post('/repairs', dependencies=[auth('fri')])
    def repair(body: RepairRequest):
        check_controls_scope(settings, body)
        return request(store, body.model_dump())

    @app.post('/repairs/own', dependencies=[auth('fri')])
    def own_fault(body: OwnFault):
        return own(store, {**body.model_dump(), 'guild_id': settings.guild_id})

    @app.post('/repairs/undecided', dependencies=[auth('fri')])
    def next_undecided():
        return undecided(store)

    @app.post('/repairs/{job_id}/decide', dependencies=[auth('fri')])
    def decision(job_id: str, body: Decision):
        return {'state': decide(store, job_id, **body.model_dump())}

    @app.post('/repairs/recent', dependencies=[auth('fri')])
    def recent(body: Recent):
        check_controls_scope(settings, body)
        channel = body.conversation_id.split(':')[1]
        if not channel.isdigit():
            raise ValueError('Invalid source channel')
        guild = body.guild_id if body.conversation_id.startswith('public:') else '@me'
        prefix = f'https://discord.com/channels/{guild}/{channel}/'
        with store.connection() as db:
            rows = db.execute('SELECT j.id,j.state,j.result,j.updated FROM jobs j JOIN repair_jobs r '
                'ON r.job_id=j.id WHERE j.guild_id=? AND j.user_id=? AND j.source_url LIKE ? '
                f'AND (j.id IN {FRI_JOBS})=? '
                'ORDER BY j.created DESC LIMIT 3', (body.guild_id, body.user_id, prefix+'%', body.bot == 'fri')).fetchall()
            return {'repairs': [shown(db, dict(row)) for row in rows]}
