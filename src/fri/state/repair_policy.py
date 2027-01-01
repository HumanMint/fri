"""What the coding worker must prove before the owner, or Fri itself for a repair, decides on its change."""

import re

from .reviews import request_reference

POLICY = 'existing-features-v1'
FRI_POLICY = 'existing-features-fri-v1'  # A job about Fri's own code: an older Fri refuses it instead of taking it for Gene's.
FRI_JOBS = f"(SELECT job_id FROM repair_jobs WHERE policy='{FRI_POLICY}')"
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
    """Whether the worker's evidence is complete and about this exact commit. It never approves anything."""
    if job['kind'] != 'repair':
        return allowed(proposal.get('review'))
    evidence = proposal.get('repair_verification')
    return bool(isinstance(evidence, dict) and record and record['policy'] in (POLICY, FRI_POLICY) and
        record['request_ref'] == request_reference(job) and
        evidence.get('policy') == record['policy'] and evidence.get('sha') == proposal.get('sha') and
        evidence.get('base_sha') == proposal.get('base_sha') and
        evidence.get('request_ref') == record['request_ref'] and
        evidence.get('regression_path') == regression_path(job['id']) and
        isinstance(evidence.get('regression_hash'), str) and
        re.fullmatch(r'[a-f0-9]{64}', evidence['regression_hash']) and
        all(evidence.get(k) is True for k in ('baseline_passed', 'base_failed', 'candidate_passed')) and
        allowed(evidence.get('verification')) and allowed(evidence.get('review')))
