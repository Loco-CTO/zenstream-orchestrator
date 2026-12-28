"""Translate Bazarr language identifiers at the subtitle boundary."""

import re

from langcodes import tag_is_valid

# Bazarr defines these non-ISO codes in languages/custom_lang.py. Their
# underlying languages have regional tags in subtitle filenames.
_CUSTOM_TAGS = {"zt": "zh-TW", "pb": "pt-BR", "ea": "es-MX"}


def bazarr_language_tag(code: object) -> str | None:
    """Return the filename/display tag for a Bazarr language code."""
    if not isinstance(code, str) or not re.fullmatch(r"[a-z]{2}", code):
        return None
    if code in _CUSTOM_TAGS:
        return _CUSTOM_TAGS[code]
    if not tag_is_valid(code):
        return None
    # Preserve Bazarr's ISO code. Some language libraries canonicalize tl to
    # fil or sh to sr-Latn, while Bazarr's filename uses the original code.
    return code
