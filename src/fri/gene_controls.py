"""Small audited command catalog. Model output cannot select arbitrary Red commands."""

import re
import unicodedata

from .state.gene_controls import (  # noqa: F401
    COMMANDS,
    CORRECTION_SECONDS,
    arguments,
    control_text,
    current_music_context,
    grounded,
    quick_control,
)


def own_words(argument, text):
    """Every word of a command argument comes from the member's own message."""
    if argument.casefold() in text.casefold():
        return True
    return words(argument) <= words(text)

def words(text):
    # Case, accents and punctuation may differ ("Halo Beyonce" from "Halo by Beyoncé"); words may not.
    folded = unicodedata.normalize('NFKD', text.casefold())
    return set(re.findall(r'\w+', ''.join(c for c in folded if not unicodedata.combining(c))))
