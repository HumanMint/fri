"""The mapping keys a payload may use outside a `Readable` (I-1, C-2): every key a transport reads is
listed here, in one file, so a key can't carry text. A data key becomes a value, in a list of
`{"key": ..., "value": ...}` pairs. Categories add the keys their payloads need, in review; a name
that equals a listed key says only that it is a listed word."""

KEY_NAMES: frozenset[str] = frozenset(
    {
        "content",
        "label",
        "items",
        "count",
        "flag",
        "file",
        "pairs",
        "key",
        "value",
        "target",
        "nested",
    }
)
