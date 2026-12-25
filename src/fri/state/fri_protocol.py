"""Versioned wire compatibility, independent of settings revisions or Gene cog SHAs."""

PROTOCOL = 'gene-fri/1'
CAPABILITIES = ('scoped-context', 'gene-controls', 'owner-reviews', 'privacy-revisions',
                'workspace-outbox', 'social-outbox', 'research-receipts', 'agent-learning',
                'event-mention-chat', 'turn-provenance')


def contract():
    return {'protocol': PROTOCOL, 'capabilities': list(CAPABILITIES),
            'deployment_authority': 'gene-controller'}
