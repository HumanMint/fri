"""Item edits invalidate derivations without revoking confirmed reminder delivery."""


import pytest

from compat_tests.test_fri_social import DM, api, confirmed, due, future, reminder, runtime, source  # noqa: F401
from fri.state.fri_memory_store import edit, entries
from fri.state.fri_social_store import Social
from fri.state.store import Store


def preference(store, revision=0):
    store.save_chat('123', 'public:456', '10', revision, 'I like chess', 'noted', 'model', 'high',
                    notes=[{'category': 'games', 'evidence': 'I like chess'}])
    return entries(store, '123', 'public:456', '10')['entries'][0]


def change_preference(store, note, action='remove', revision=0):
    return edit(store, '123', 'public:456', '10', note['id'], revision,
                source(40+revision, public=True, interaction=True).model_dump(), action,
                'I prefer Terraria' if action == 'replace' else '')


@pytest.mark.parametrize('action', ['remove', 'replace'])
@pytest.mark.parametrize('stage', ['scheduled', 'claimed', 'sending'])
def test_item_edit_preserves_confirmed_state_and_lease_across_restart(store, stage, action):
    social = Social(store)
    row = confirmed(social, 1)
    note = preference(store)
    due(store, row['id'])
    if stage != 'scheduled':
        claim = social.reminder_claim()
        if stage == 'sending':
            social.reminder_sending(row['id'], claim['lease'])
    with store.connection() as db:
        before = social.reminder_row(db, row['id'])
    state = change_preference(store, note, action)
    assert state['revision'] == 1
    social = Social(Store(store.path))
    with store.connection() as db:
        after = social.reminder_row(db, row['id'])
    assert after == {**before, 'revision': 1}
    if stage == 'scheduled':
        claim = social.reminder_claim()
        assert claim['id'] == row['id']
    if stage != 'sending':
        assert social.reminder_sending(row['id'], claim['lease'])['state'] == 'sending'
    assert social.reminder_claim() is None
    with pytest.raises(ValueError):
        social.reminder_sending(row['id'], claim['lease'])
    social.reminder_finish(row['id'], claim['lease'], 'sent', '987')
    assert Social(Store(store.path)).reminder_claim() is None
    assert social.reminder_list(DM)['items'][0]['state'] == 'sent'


@pytest.mark.parametrize('stage', ['scheduled', 'claimed', 'sending'])
def test_global_forget_after_item_edit_erases_even_preserved_confirmations(store, stage):
    social = Social(store)
    row = confirmed(social, 1)
    note = preference(store)
    due(store, row['id'])
    if stage != 'scheduled':
        claim = social.reminder_claim()
        if stage == 'sending':
            social.reminder_sending(row['id'], claim['lease'])
    change_preference(store, note)
    store.personal_control('10', 'disable')
    assert Social(Store(store.path)).reminder_claim() is None
    assert not social.reminder_list(DM)['items']
    if stage != 'scheduled':
        with pytest.raises(KeyError):
            social.reminder_sending(row['id'], claim['lease'])
        with pytest.raises(KeyError):
            social.reminder_finish(row['id'], claim['lease'], 'sent', '987')


