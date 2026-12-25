from dataclasses import replace

from compat_tests.test_fri_agent import record
from fri.state.fri_agent_store import AgentStore


def complete(learning, outcome='note'):
    """A finished learning pass over #1 and its pending report."""
    clock, store, settings, _ = learning
    scheduler = AgentStore(store, replace(settings, agent_history_channels='1'))
    claim = scheduler.claim()
    records = [] if outcome == 'empty' else [
        record(claim, user_id='11', role_id='someone else' if outcome == 'ineligible' else '90')]
    notes = [{'source_id': '100', 'category': 'music', 'evidence': 'I love trance'}]
    scheduler.finish(claim['id'], records, {'summary': 'Music discussion', 'notes': notes}, len(records), '100', {},
                     error='Model unavailable' if outcome == 'error' else '')
    return clock, store, settings, scheduler, scheduler.report(claim['id'])
