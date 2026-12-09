from compat_tests.test_fri_exploration import archive, assigned, finish, note, row
from compat_tests.test_fri_learning import learning as learning


def complete(learning, outcome='note'):
    clock, store, settings, scheduler = archive(learning)
    claim = assigned(scheduler, scheduler.claim())
    scheduler.exploration.prepare(claim['id'], '11', '', 'Read an unread slice')
    item = row(clock[0]-86400)
    if outcome == 'duplicate':
        with store.connection() as db:
            db.execute('INSERT INTO fri_explore_seen VALUES (?,?,?,?)', (item['id'], '1', '11', clock[0]))
        scheduler.finish(claim['id'], [], {}, 1, item['id'], True, {}, scanned_ids=[item['id']])
    else:
        finish(scheduler, claim, [] if outcome == 'empty' else [item],
               observations=[note(item)], error='Model unavailable' if outcome == 'error' else '')
    return clock, store, settings, scheduler, scheduler.report(claim['id'])
