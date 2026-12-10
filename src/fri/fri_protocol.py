"""Versioned wire compatibility, independent of settings revisions or Gene cog SHAs."""

from .state.fri_protocol import CAPABILITIES, PROTOCOL
from .state.fri_protocol import contract as contract


def compatible(value):
    """Whether Fri runs with this contract. Every capability is a name: a list holding anything else (an object, a
    list) isn't one, so Fri keeps what it read before rather than fail building its capabilities (fri #350)."""
    return (isinstance(value, dict) and value.get('protocol') == PROTOCOL
            and value.get('deployment_authority') == 'gene-controller'
            and isinstance(value.get('capabilities'), list)
            and all(isinstance(item, str) for item in value['capabilities'])
            and all(item in value['capabilities'] for item in CAPABILITIES))
