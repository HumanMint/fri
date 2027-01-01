"""References and routing for explicit owner reviews, independent of model output."""

import hashlib
import json
import re

REVIEW_ID = re.compile(
    r'^fri:review:(?P<phase>i|r):(?P<decision>a|x):(?P<job_id>[a-f0-9]{12}):'
    r'(?P<reference>[a-f0-9]{64}|[a-f0-9]{40})$'
)


def request_reference(job):
    fields = {key: job[key] for key in ('id', 'guild_id', 'user_id', 'source_id', 'source_url', 'body')}
    return hashlib.sha256(json.dumps(fields, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def pending_review(job):
    if job['state'] == 'awaiting_owner':
        return 'intake', request_reference(job)
    if job['state'] == 'review' and job.get('proposal'):
        return 'release', job['proposal']['sha']
    return None


def pending_notice(job, fix=None):
    """fix: Fri's own decision about a repair, if there is one (see repair_decisions)."""
    state = fix and fix['state']
    if state in ('deciding', 'yes') and job['state'] == 'review':
        return None
    if (state == 'taken_back' and job['state'] == 'rejected' or
            state == 'live' and job['state'] in ('approved', 'deployed')):  # Merged and released later is no news.
        fields = {key: fix[key] for key in ('job_id', 'state', 'sha', 'wrong', 'works', 'restart_s')}
        return state, hashlib.sha256(json.dumps(fields, sort_keys=True).encode()).hexdigest()
    if review := pending_review(job):
        return review
    if job['state'] not in ('queued', 'building', 'approved', 'deploying', 'deployed',
                            'failed', 'needs_attention', 'rejected', 'closed'):
        return None
    fields = {key: job.get(key) for key in ('id', 'state', 'result', 'approved_sha')}
    return 'status', hashlib.sha256(json.dumps(fields, sort_keys=True).encode()).hexdigest()


def owner_dm_component(interaction, bot_id, owner_id, pattern=REVIEW_ID):
    """Allow only the owner's review buttons, or those `pattern` names, on our own DM messages."""
    if not bot_id or not owner_id or getattr(interaction, 'guild_id', None) is not None:
        return False
    if str(getattr(getattr(interaction, 'user', None), 'id', '')) != str(owner_id):
        return False
    kind = getattr(interaction, 'type', None)
    if getattr(kind, 'value', kind) != 3:
        return False
    message = getattr(interaction, 'message', None)
    if getattr(getattr(message, 'author', None), 'id', None) != bot_id:
        return False
    data = getattr(interaction, 'data', None)
    custom_id = data.get('custom_id') if isinstance(data, dict) else None
    return isinstance(custom_id, str) and pattern.fullmatch(custom_id) is not None
