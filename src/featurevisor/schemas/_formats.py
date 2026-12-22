"""What each format accepts: the text Featurevisor's own operators compare. Any other shape of text is a
project's own pattern."""

from __future__ import annotations

from typing import Any

from ..compare_versions import is_valid_version
from ..conditions import get_portable_timestamp

# The formats this release checks.
FORMAT_NAMES = ("date-time", "date", "semver")


def matches_format(format_: Any, text: str) -> bool:
    """Whether text meets a format, which any text does for one this release does not read."""
    if format_ == "date-time":
        return get_portable_timestamp(text) is not None
    if format_ == "date":
        # A day that exists, in the years timestamps cover.
        return len(text) == 10 and get_portable_timestamp(f"{text}T00:00:00Z") is not None
    if format_ == "semver":
        return is_valid_version(text)
    return True
