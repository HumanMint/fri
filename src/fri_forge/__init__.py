"""The keyless forge (D-005, I-10): a job wrapper, its job-API client and the egress proxy.

A separate process with no member data. From `fri` it imports only `fri.kernel` (an import test
enforces it), and it never sends, dispatches or commits through the kernel's sinks.
"""
