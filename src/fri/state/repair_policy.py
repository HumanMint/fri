"""Trusted boundaries for the owner's standing authorization of existing-feature repairs."""

import re

from .reviews import request_reference

POLICY = 'existing-features-v1'
ACTOR = 'policy:' + POLICY
REVIEW_MODEL, REVIEW_EFFORT = 'gpt-6.2-sol', 'xhigh'
# Evidence from either reviewer counts, so proposals pending under the Codex-only evidence stay valid.
REVIEWERS = {(REVIEW_MODEL, REVIEW_EFFORT), ('claude-opus-5-5', REVIEW_EFFORT)}


def regression_path(job_id):
    if not re.fullmatch(r'[a-f0-9]{12}', job_id):
        raise ValueError('Invalid repair identifier')
    return f'tests/features/test_repair_{job_id}.py'


def authorized(job, record, proposal):
    """Only the trusted worker's complete, commit-bound evidence can use this policy."""
    evidence = proposal.get('repair_verification') or {}
    if not isinstance(evidence, dict):
        return False
    return bool(record and record['policy'] == POLICY and
        record['request_ref'] == request_reference(job) and
        record['base_sha'] == proposal.get('base_sha') and
        evidence.get('policy') == POLICY and evidence.get('sha') == proposal.get('sha') and
        evidence.get('base_sha') == record['base_sha'] and
        evidence.get('request_ref') == record['request_ref'] and
        evidence.get('regression_path') == regression_path(job['id']) and
        isinstance(evidence.get('regression_hash'), str) and
        re.fullmatch(r'[a-f0-9]{64}', evidence['regression_hash']) and
        all(evidence.get(k) is True for k in ('baseline_passed', 'base_failed', 'candidate_passed')) and
        all(isinstance(evidence.get(k), dict) and evidence[k].get('decision') == 'allow' and
            all(isinstance(evidence[k].get(field), str) for field in ('model', 'effort')) and
            (evidence[k].get('model'), evidence[k].get('effort')) in REVIEWERS and
            isinstance(evidence[k].get('reason'), str) and 10 <= len(evidence[k]['reason']) <= 2000
            for k in ('verification', 'review')))
