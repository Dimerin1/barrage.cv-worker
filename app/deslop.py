"""Deslop pass for AI-generated text. Removes em dashes and other AI slop markers before form filling. Per FILL-06."""

from __future__ import annotations


def deslop(text: str | None) -> str:
    """Clean AI-generated text by replacing fancy Unicode characters with ASCII equivalents.

    Transformations (in order):
      1. Em dash (U+2014) -> hyphen
      2. En dash (U+2013) -> hyphen
      3. Fancy single quotes (U+2018, U+2019) -> ASCII apostrophe
      4. Fancy double quotes (U+201C, U+201D) -> ASCII double quote
      5. Horizontal ellipsis (U+2026) -> three dots
      6. Strip leading/trailing whitespace
    """
    if not text:
        return ""

    result = text
    result = result.replace("\u2014", "-")   # em dash
    result = result.replace("\u2013", "-")   # en dash
    result = result.replace("\u2018", "'")   # left single quote
    result = result.replace("\u2019", "'")   # right single quote
    result = result.replace("\u201c", '"')   # left double quote
    result = result.replace("\u201d", '"')   # right double quote
    result = result.replace("\u2026", "...")  # horizontal ellipsis
    return result.strip()
