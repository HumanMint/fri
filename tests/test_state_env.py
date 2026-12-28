import pytest

from fri.state.embed import outside_address, settings_from_env

OK = {'GENE_DB': '/state/gene.sqlite3', 'FRI_DATA': '/data', 'GENE_GUILD_ID': '1', 'GENE_OWNER_ID': '2',
      'GENE_RUNTIME_TOKEN': 'r' * 32, 'GENE_FRI_TOKEN': 'f' * 32, 'GENE_WORKSHOP_CHANNEL_ID': '3', 'FRI_CHANNEL_IDS': '4,5',
      'FRI_WEB_SEARCH_ENABLED': 'true'}


def test_settings_come_from_the_same_names_the_controller_always_read():
    settings = settings_from_env(OK)
    assert (str(settings.db), settings.guild_id, settings.owner_id, settings.workshop_channel_id) == ('/state/gene.sqlite3', '1', '2', '3')
    assert settings.agent_channels == '4,5' and settings.web_search_enabled
    assert (settings.runtime_token, settings.fri_token) == ('r' * 32, 'f' * 32)


def test_worker_and_deploy_tokens_are_random_per_boot_and_never_the_environment_s():
    one, two = settings_from_env({**OK, 'GENE_WORKER_TOKEN': 'w' * 32, 'GENE_DEPLOY_TOKEN': 'd' * 32}), settings_from_env(OK)
    assert len({one.worker_token, one.deploy_token, two.worker_token, two.deploy_token}) == 4
    assert 'w' * 32 not in (one.worker_token, two.worker_token) and 'd' * 32 not in (one.deploy_token, two.deploy_token)


def test_a_coding_worker_exists_only_with_its_own_token_in_the_environment():
    without, given = settings_from_env(OK), settings_from_env({**OK, 'FRI_WORKER_TOKEN': 'w' * 32})
    assert not without.worker and len(without.worker_token) >= 32
    assert given.worker and given.worker_token == 'w' * 32 != given.deploy_token


@pytest.mark.parametrize('more,message', [
    ({'FRI_WORKER_TOKEN': 'w' * 31}, 'Four distinct service tokens'),
    ({'FRI_WORKER_TOKEN': 'r' * 32}, 'Four distinct service tokens'),
    ({'GENE_FRI_TOKEN': 'f' * 31}, 'Four distinct service tokens'),
    ({'GENE_RUNTIME_TOKEN': ''}, 'Four distinct service tokens'),
    ({'GENE_FRI_TOKEN': 'r' * 32}, 'Four distinct service tokens'),  # Fri's and Red's must differ.
    ({'GENE_DB': ''}, 'GENE_DB must be set'),
    ({'GENE_DB': '/data/gene.sqlite3'}, 'different directory'),  # Same directory as FRI_DATA.
    ({'GENE_DB': '/data/state/gene.sqlite3'}, 'different directory'),  # Inside it.
    ({'FRI_DATA': '/state/fri'}, 'different directory'),  # FRI_DATA inside the database's directory.
])
def test_the_start_is_refused(more, message):
    with pytest.raises(ValueError, match=message):
        settings_from_env({**OK, **more})


def test_a_missing_gene_db_is_refused_not_defaulted():
    without = {key: value for key, value in OK.items() if key != 'GENE_DB'}
    with pytest.raises(ValueError, match='GENE_DB must be set'):
        settings_from_env(without)


def test_the_outside_listener_address():
    assert outside_address({}) == ('0.0.0.0', 8787)
    assert outside_address({'FRI_CONTROLLER_LISTEN': '10.0.0.5:9000'}) == ('10.0.0.5', 9000)
    for bad in ('8787', ':8787', 'host:', 'host:port', 'host:70000'):
        with pytest.raises(ValueError, match='host:port'):
            outside_address({'FRI_CONTROLLER_LISTEN': bad})
