"""The lifted controller copies stay byte for byte what they were lifted as.

Gene's host-side tools open the same database with Gene's own copy of these modules until D-002 step 3, so a
silent edit here would let the two drift. Changing a lifted file is a deliberate act: update its hash in the same
commit, say why, and track any intended port to Gene's copy.
"""
import hashlib
from pathlib import Path

import fri.state

# Source: Gene commit dfaab9f7b68840f0b0ab9643935b1e74310d5f7a, src/gene/<name>.
# Five withdrawal modules follow Gene 67a50021ca20d7e2350def765950bb6fd34294a2.
# api.py shares request validation; control_api.py and control_store.py share the recent selector.
# fri_agent_api.py shares scope; fri_agent_store.py and fri_explore_store.py share history topic selection.
# These history changes are Fri-only until ported to Gene.
# gene_controls.py holds shared grounding. These intentional Fri-side changes are not yet ported to Gene.
LIFTED = {
    'api.py': '1827af796dd26dfb2b7ddbdbe984ed695a38a1dec31f6e2050009984a8094cdf',
    'config.py': '9b2b353dbc2f59baf220dbe96507d72d3c25828bc7e43ac80474e5510dbf7f43',
    'control_api.py': '1ee71a5a9617a93f46ff75526fcd6559242e79850693607652766e68fa9e88fe',
    'control_store.py': 'd4f171fc7d06b673023e468ec89f28c3575027a6940b1086b41d419fd2c2f086',
    'fri_agent_api.py': '1a9aa16747803a082597f924bd669db849abe22be03972a136654c87c8563946',
    'fri_agent_store.py': '89f6215191f83d8842818f6bd83e97fd06d50b83039ad6fc3cd5ca98224ec03b',
    'fri_channel_withdrawal.py': 'f0a86b640f0dbd5bbb8029ba89596acf6a60b79010a35befc42d9f108c807454',
    'fri_context.py': 'e8f3ffc9d06a0849e12511dcabc32d7fdb6113c514362d5f52500f36b74aca67',
    'fri_conversation.py': '0f405fcd6f9e275c2736779b340e3a8b248969774fe66c17dc5f4d4a495a6c31',
    'fri_explore_store.py': '738aea5f6fd39e078470167b221756f83054502f88fd5d1007983aa2028efda6',
    'fri_learning_sources.py': '22a96836852cc586212d2025e1791c81aed0ee4aa9d32259e8f5ab5d5ab234f5',
    'fri_member_summary.py': 'c4e58e3009f8d3c6cf284fa670d8e033cc5ac64211c119447c2c2dc5ad78dab1',
    'fri_memory.py': 'd014370e0963b792cf8cbac26db34fb74bb1fd8ead4543dfd0ccd95200d4a46a',
    'fri_memory_eval.py': 'e438c462735794dee7e7177e5a9a074b09a8c73e3f604c17a4f5fe7ecd8be826',
    'fri_memory_store.py': '3797d019dab74710fc869888681b79fff0fb5ba24d24a2407b05d2432a7057f2',
    'fri_mentions.py': '9c0287a3eadf7f0e356aa57b363fed34718808a601bfb2546dd01249235a5f31',
    'fri_operation_api.py': '69b99d892fe981c40ea874efe1cbd51a398f9b9f130fe2c6305fba779aeb8404',
    'fri_operation_store.py': '41e149aa98c2bf31fe218b37150624b037781c5c1f41e0324158899e0644b429',
    'fri_pending.py': '24ad5107388efd8734274585e1e251c692ce7379170e4ea0705b3a5384459e94',
    'fri_protocol.py': '8f60d1e43b50a052b3c6d926e539200743a23967b51a3adfe254785184c92aed',
    'fri_reply_checks.py': '3058cb81a49d4e382cf017d98a5efdb56f70b54139004c58e4ee4a01e03f7a1f',
    'fri_research.py': 'c85db9a5ebe1759e421ff89c7e341b96b9c15cc2e1663edb82a05e8f29e10bab',
    'fri_responses.py': 'fee7e00e3354f213ca7e78abdb876dd0637ba2b689b8b09ae2d05538990989ec',
    'fri_social_api.py': '6e944bae787910b5f2e147b211311828ccf34a9c4c4cd916d56773ed606a44f4',
    'fri_social_store.py': 'e24e2786aa2754804b4473b1cd621653f46f51efa1d42eb44cc3c491d2cfeea5',
    'fri_workspace_api.py': '1829fb1652941f15ff2d3ac01a0d3859771d278cd9888e29851236932f4e0e50',
    'fri_workspace_store.py': 'cc5731598bd890b8a763b037a3a06f750845f65446ff45e55340ca3b22fe3797',
    'gene_controls.py': '45c8038e89d5bd7cd03ad664e4c797a8debbae571b0ed5cf2e7f9a7af4c77070',
    'maintenance.py': '659af5d410293bf82b2402a2a821d5fe3ecce1032a342efb81e82d071dde62f0',
    'policy.py': '7ec6131641b31cd5072cbe8db8a5a959eefa0f7770c7ff2cd5eaac7c1b8ae57f',
    'privacy.py': '3534ba763c5442333e51f59ae07d996c8f808931d2ae0882d6021fefd2fa911c',
    'repair_api.py': '2ba2873a72357c526832571d9d577dcff90d4e861fc7afef44aa747be76b2655',
    'repair_policy.py': '855b9d7d956871a4c7f080404dbc561495d203218d50ee699b10c0db41fd1701',
    'repair_store.py': '34a318ac1a9acb7de268ea204113e5d9ac33baf3d69bc7be430849d9b8693eed',
    'requester_notices.py': '4c18bc325f12058bf752509fa7b1b2c175740795556c6ecfe73b26c122834c55',
    'reviews.py': 'e2946a6ffc20f05475724bd461246b5dac6e42e1a9d09a01a75d2bb646cd66d2',
    'runtime_state.py': '690a2eda2e2977fb4530b8881b0b2adde2ac09140a272e1d47030a4c92364203',
    'saved_answers.py': '70c97ea3309b9104190646ce131881e57e783b69af15af6ebfb558cf22758bb3',
    'store.py': '3b5c6e48af244dbaeccffaa4bd42c9b1017280349199ca295dce9aa128468396',
    'web_policy.py': '2b89d0b99bc8f3340d001f9f8c648318e0b50110196f2c7383b4854c891117ee',
}


def test_the_lifted_controller_modules_are_unchanged():
    root = Path(fri.state.__file__).parent
    assert len(LIFTED) == 40
    changed = {name for name, digest in LIFTED.items()
               if hashlib.sha256((root / name).read_bytes()).hexdigest() != digest}
    assert not changed, changed
