"""What the coding worker must prove before the owner, or Fri itself for a repair, decides on its change."""

import re

from .reviews import request_reference

POLICY = 'existing-features-v1'
ACTOR = 'policy:' + POLICY
REVIEW_MODEL, REVIEW_EFFORT = 'claude-opus-5-6', 'high'  # Gene's worker uses the same, for the coding too.


def regression_path(job_id):
    if not re.fullmatch(r'[a-f0-9]{12}', job_id):
        raise ValueError('Invalid repair identifier')
    return f'tests/features/test_repair_{job_id}.py'


def allowed(verdict):
    """A checking agent's complete yes."""
    return (isinstance(verdict, dict) and verdict.get('decision') == 'allow' and
            (verdict.get('model'), verdict.get('effort')) == (REVIEW_MODEL, REVIEW_EFFORT) and
            isinstance(verdict.get('reason'), str) and 10 <= len(verdict['reason']) <= 2000)


def checked(job, record, proposal):
    """Whether the worker's evidence is complete and about this exact commit. It never approves
    anything: that takes the owner's yes, or Fri's own to a repair's exact commit (repair_decisions, since 2026-12-31)."""
    if job['kind'] != 'repair':
        return allowed(proposal.get('review'))
    evidence = proposal.get('repair_verification')
    return bool(isinstance(evidence, dict) and record and record['policy'] == POLICY and
        record['request_ref'] == request_reference(job) and
        evidence.get('policy') == POLICY and evidence.get('sha') == proposal.get('sha') and
        evidence.get('base_sha') == proposal.get('base_sha') and
        evidence.get('request_ref') == record['request_ref'] and
        evidence.get('regression_path') == regression_path(job['id']) and
        isinstance(evidence.get('regression_hash'), str) and
        re.fullmatch(r'[a-f0-9]{64}', evidence['regression_hash']) and
        all(evidence.get(k) is True for k in ('baseline_passed', 'base_failed', 'candidate_passed')) and
        allowed(evidence.get('verification')) and allowed(evidence.get('review')))
