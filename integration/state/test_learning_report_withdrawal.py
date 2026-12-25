"""HumanMint/gene#244: a learning report, its card and the channel summary keep nothing from a message taken back.

A learning pass in #1 reads two messages of member 11's, saves a stated preference from the first and summarizes both.
Its report (the summary and the exact disclosure line), the report's card and the channel's summary then reach the
owner's DM, the owner's learning tool and Fri's context in that channel. Once a message the pass read is withdrawn
(edited or deleted, by ID or by its exchange's scope), none of that may keep its words: the report and card keep a
wordless breadcrumb, delivered or not, and the channel summary goes. One that read neither stays.
"""
from dataclasses import replace

import pytest
from compat_tests.test_fri_learning import learning  # noqa: F401 (the fixture)
from fastapi.testclient import TestClient

from fri.state.api import create_app
from fri.state.fri_agent_store import AgentStore, snowflake_floor
from state.test_saved_withdrawal import withdraw_saved

LIKE, OTHER, SUMMARY = 'I love trance', 'see you at the rave at nine', 'They planned a trance night'


def passed(learning):  # noqa: F811
    """A finished pass over #1: member 11's two messages, a preference saved from the first, both summarized."""
    clock, store, settings, _ = learning
    settings = replace(settings, agent_history_channels='1')
    scheduler, started = AgentStore(store, settings), clock[0]-7200
    with store.connection() as db:
        scheduler.put(db, 'started', started)
        scheduler.put(db, 'cursors', {'1': {'before': '100', 'done_at': clock[0]-3600}})
    claim = scheduler.claim()
    said, other = (str(int(snowflake_floor(started+offset))+1) for offset in (600, 700))
    records = [{'id': said, 'user_id': '11', 'role_id': '90', 'revision': 0, 'text': LIKE, 'at': started+600},
               {'id': other, 'user_id': '11', 'role_id': '90', 'revision': 0, 'text': OTHER, 'at': started+700}]
    result = {'summary': SUMMARY, 'notes': [{'source_id': said, 'category': 'music', 'evidence': LIKE}]}
    scheduler.finish(claim['id'], records, result, 2, said, {}, newest_id=other)
    [report] = scheduler.reports()
    assert SUMMARY in report['body'] and f'11 / music: {LIKE}' in report['body']
    assert report['card']['summary'] == SUMMARY
    assert scheduler.context('1', '11')['summary'] == SUMMARY
    return scheduler, report['id'], said, other


def unsent(at):
    """A message ID sent at `at` (Discord's time) that the pass never read."""
    return str(int(snowflake_floor(at))+7)


def kept_words(scheduler, report_id):
    """Whether any of the pass's words are still kept: its report (pending or not), card, channel summary, or the
    learning tool's evidence."""
    report = scheduler.report(report_id)
    overview = scheduler.overview()
    text = str([report, overview['reports'], overview['summaries'], scheduler.context('1', '11')['summary']])
    return any(words in text for words in (LIKE, SUMMARY, 'trance'))


def withdraw(store, settings, message, how):
    if how == 'by ID, over the API':
        assert withdraw_saved(TestClient(create_app(settings)), message).status_code == 200
    elif how in ('deleted by ID', 'edited by ID'):
        store.withdraw_saved('123', [message], deleted=how.startswith('deleted'))
    else:  # Its exchange's scope, as Fri withdraws one it saved.
        store.withdraw_turn('123', 'public:1', '11', message, deleted=False)


HOWS = ['by ID, over the API', 'deleted by ID', 'edited by ID', 'by its scope']


@pytest.mark.parametrize('how', HOWS)
@pytest.mark.parametrize('which', ['the disclosure', 'another message the pass read'])
def test_the_repro_a_withdrawn_message_leaves_no_words_in_the_report_its_card_or_the_summary(learning, how, which):  # noqa: F811
    """The issue: the message withdrawn through the existing API, and reports() still returned the summary and the
    exact disclosure line, ready for delivery. The other message holds no note, so on main nothing was even looked at."""
    _, store, settings, _ = learning
    scheduler, report_id, said, other = passed(learning)
    withdraw(store, settings, said if which == 'the disclosure' else other, how)
    assert not kept_words(scheduler, report_id)
    [pending] = scheduler.reports()
    assert pending['id'] == report_id  # Still delivered, as a breadcrumb: the owner sees the pass ran.
    assert 'taken back' in pending['body'] and pending['body'].startswith('Learning pass ')
    assert pending['card']['summary'] == '' and pending['card']['findings'] == [] and pending['card']['withdrawn']
    assert pending['card']['channel_id'] == '1'


def test_a_delivered_report_keeps_only_its_breadcrumb(learning):  # noqa: F811
    _, store, settings, _ = learning
    scheduler, report_id, said, _ = passed(learning)
    scheduler.delivered(report_id)
    store.withdraw_saved('123', [said], deleted=True)
    assert not kept_words(scheduler, report_id) and 'taken back' in scheduler.report(report_id)['body']


def test_a_message_the_pass_never_read_leaves_everything(learning):  # noqa: F811
    clock, store, _, _ = learning
    scheduler, report_id, _, _ = passed(learning)
    for how in (True, False):
        store.withdraw_saved('123', [unsent(clock[0]-7200+650)], deleted=how)
    assert kept_words(scheduler, report_id)
    assert scheduler.reports()[0]['card']['summary'] == SUMMARY


def test_a_report_and_summary_with_no_record_of_what_they_read_go_with_any_message_withdrawn_by_id(learning):  # noqa: F811
    clock, store, _, _ = learning
    scheduler, report_id, _, _ = passed(learning)
    with store.connection() as db:
        db.execute('DELETE FROM fri_learning_sources')
    store.withdraw_saved('123', [unsent(clock[0]-7200+650)], deleted=True)
    assert not kept_words(scheduler, report_id) and 'taken back' in scheduler.report(report_id)['body']
