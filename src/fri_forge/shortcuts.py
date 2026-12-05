"""Pieces that belong in `fri.kernel` and aren't there yet at the base. Each is a parameter of the gate,
the proxy or the job wrapper, wired in `__main__`, and goes away when its kernel home exists.

Nothing is copied from elsewhere in `fri`: these are the forge's own minimal versions.
"""

from __future__ import annotations

import re
from typing import Iterable, Mapping

# shortcut: credential patterns, until A-4 moves `privacy` into `fri.kernel`; replace with its
# `source_has_credentials` and `clean`. Covers the token formats and literal secret assignments.
_TOKENS = [
    re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9_]{16,}|github_pat_[A-Za-z0-9_]{16,})\b"),
    re.compile(r"\bsk-[A-Za-z0-9_-]{16,}\b"),
    re.compile(r"(?i)\b(?:mfa\.[\w-]{20,}|[\w-]{23,28}\.[\w-]{6}\.[\w-]{25,})\b"),
    re.compile(r"(?i)(?:authorization\s*[:=]\s*(?:bearer|bot)\s+)\S+"),
    re.compile(r"-----BEGIN [^-]*PRIVATE KEY-----.*?-----END [^-]*PRIVATE KEY-----", re.S),
]
_NAME = r"(?:password|passwd|token|api[_ -]?key|secret)"
_ASSIGNMENT = re.compile(r"(?im)\b" + _NAME + r"\s*[:=]\s*['\"]?[^\s'\"]{6,}")
_LITERAL = re.compile(r"(?im)\b" + _NAME + r"['\"]?\s*(?::\s*str\s*)?[:=]\s*[rubf]*(['\"])([^\n'\"]{6,})\1")


def has_credentials(text: str, is_source: bool) -> bool:
    """Source: a known token format anywhere, or a secret name assigned a string literal (an environment
    lookup is a reference, not a secret). Other text: also any `name = value` assignment."""
    if any(p.search(text) for p in _TOKENS):
        return True
    return bool((_LITERAL if is_source else _ASSIGNMENT).search(text))


def clean(text: str, limit: int = 2000) -> str:
    for pattern in (*_TOKENS, _ASSIGNMENT):
        text = pattern.sub("[REDACTED]", text)
    return text.replace("\x00", "").strip()[:limit]


# shortcut: dollars per million tokens (= micro-dollars per token): input, output, cache read, cache
# write. Until `kernel.budget` holds the one price table; replace with it.
PRICES: Mapping[str, tuple[float, float, float, float]] = {
    "claude-opus-5-5": (4.0, 20.0, 0.20, 5.0),
    "claude-sonnet-5-5": (2.0, 10.0, 0.10, 2.5),
}

# shortcut: the synthetic-text rules of I-10, until `kernel.synthetic.check` exists; replace with it.
_SNOWFLAKE = re.compile(r"(?<!\d)\d{15,}(?!\d)")
_MENTION = re.compile(r"<(?:@[!&]?|#)\d+>|@(?:everyone|here)\b")
_LINK = re.compile(r"(?i)(?:discord(?:app)?\.com/channels/|discord\.gg/)")


def check_spec(spec: Mapping[str, object], deny: Iterable[str] = ()) -> str | None:
    """A reason code (never the offending text) when the spec isn't synthetic, else None."""
    text = "\n".join(str(v) for v in spec.values())
    for code, pattern in (("snowflake", _SNOWFLAKE), ("mention", _MENTION), ("link", _LINK)):
        if pattern.search(text):
            return code
    lowered = text.lower()
    if any(name and name.lower() in lowered for name in deny):
        return "denied_name"
    return None
