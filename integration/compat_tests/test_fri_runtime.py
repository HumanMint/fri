import asyncio

from fri.fri import Fri


def configured(monkeypatch):
    for key, value in {'GENE_GUILD_ID': '123', 'GENE_OWNER_ID': '10',
                       'GENE_WORKSHOP_CHANNEL_ID': '456', 'GENE_FRI_TOKEN': 'private-test-value'}.items():
        monkeypatch.setenv(key, value)
    return Fri()




def test_fri_identity_keeps_its_intents_and_invisible_status(monkeypatch):
    async def scenario():
        fri = configured(monkeypatch)
        assert fri.intents.message_content is True
        assert fri._connection._status == 'invisible'
        await fri.close()
    asyncio.run(scenario())
