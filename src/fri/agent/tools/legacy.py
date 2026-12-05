"""Today's two orders, which the prompt's bytes depend on, until the wire format changes.

WIRE: the action union's branches in fri_chat.SCHEMA's order; kinds in one tuple share one branch.
OFFER: the order Actions.available() lists the offered tools in.
"""

WIRE = (('learning_overview', 'run_learning', 'gene_diagnose'), ('read_recent',),
        ('web_search', 'web_sources', 'web_refine'), ('image_search',), ('gene_command',), ('preview_voice',),
        ('clarify',), ('work_list',), ('work_read',), ('work_save',), ('channel_capabilities',), ('prepare_post',),
        ('reminder_prepare',), ('reminder_list',), ('reminder_cancel',), ('plan_prepare',), ('history_search',))
# The kinds fri_chat.parse_reply checks by hand; every other kind is a "work" kind with its fields checked generically.
BESPOKE = frozenset(kind for group in WIRE[:7] for kind in group)
OFFER = ('read_recent', 'history_search', 'preview_voice', 'learning_overview', 'run_learning', 'web_search',
         'image_search', 'web_sources', 'gene_diagnose', 'gene_command', 'work_list', 'work_read', 'work_save',
         'channel_capabilities', 'prepare_post', 'reminder_prepare', 'reminder_list', 'reminder_cancel',
         'plan_prepare', 'clarify', 'web_refine')
