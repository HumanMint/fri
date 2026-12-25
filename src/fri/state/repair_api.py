from pydantic import Field

from .control_api import Scope, check_controls_scope
from .fri_context import ChatSource
from .repair_store import request


class RepairRequest(Scope):
    source: ChatSource
    revision: int = Field(ge=0)
    body: str = Field(min_length=5, max_length=5500)


def register(app, store, settings, auth):
    @app.post('/repairs', dependencies=[auth('fri')])
    def repair(body: RepairRequest):
        check_controls_scope(settings, body)
        return request(store, body.model_dump())

    @app.post('/repairs/recent', dependencies=[auth('fri')])
    def recent(body: Scope):
        check_controls_scope(settings, body)
        channel = body.conversation_id.split(':')[1]
        if not channel.isdigit():
            raise ValueError('Invalid source channel')
        guild = body.guild_id if body.conversation_id.startswith('public:') else '@me'
        prefix = f'https://discord.com/channels/{guild}/{channel}/'
        with store.connection() as db:
            rows = db.execute('SELECT j.id,j.state,j.result,j.updated FROM jobs j JOIN repair_jobs r '
                'ON r.job_id=j.id WHERE j.guild_id=? AND j.user_id=? AND j.source_url LIKE ? '
                'ORDER BY j.created DESC LIMIT 3', (body.guild_id, body.user_id, prefix+'%')).fetchall()
        return {'repairs': [dict(row) for row in rows]}
