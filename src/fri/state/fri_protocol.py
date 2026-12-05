"""Versioned wire compatibility, independent of settings revisions or Gene cog SHAs."""

PROTOCOL = 'gene-fri/1'
CAPABILITIES = ('scoped-context', 'gene-controls', 'owner-reviews', 'privacy-revisions',
                'workspace-outbox', 'social-outbox', 'research-receipts', 'agent-learning',
                'event-mention-chat', 'turn-provenance')
OPTIONAL = ('saved-answer-ids', 'reply-checks', 'member-profiles', 'requester-notices',
            'requester-notice-authorize',
            'usage-window', 'memory-moves', 'member-summaries',
            'author-fence', 'turn-withdrawal',
            'summary-generations', 'summary-generation-writes',
            'requester-notice-recheck', 'saved-turn-withdrawal',
            'summary-dependencies',
            'summary-holds',
            'withdrawal-sources',
            'saved-dependencies',
            'learning-withdrawals',
            'summary-sources', 'summary-rechecks',
            'history-cutoffs',
            'channel-withdrawals',
            'model-provider', 'model-claim-ready',
            'research-own-turns')  # Advertised; a controller without them is still compatible.


def contract():
    return {'protocol': PROTOCOL, 'capabilities': list(CAPABILITIES+OPTIONAL),
            'deployment_authority': 'gene-controller'}


def compatible(value):
    return (isinstance(value, dict) and value.get('protocol') == PROTOCOL
            and value.get('deployment_authority') == 'gene-controller'
            and isinstance(value.get('capabilities'), list)
            and all(item in value['capabilities'] for item in CAPABILITIES))
