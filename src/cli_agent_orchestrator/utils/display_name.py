"""Shared normalization for operator-facing terminal display names.

A display name is a label for people and graph consumers, not an address. It is
one printable line of at most ``DISPLAY_NAME_MAX_LENGTH`` Unicode code points,
with blank input reading as absent. The rules deliberately mirror
``utils.description.normalize_description``: agent-authored and profile-authored
input arrives with incidental whitespace and occasional control characters, and
terminal creation is not the place to reject a launch over a recoverable label.
"""

import re

DISPLAY_NAME_MAX_LENGTH = 64


def normalize_display_name(value: str | None, *, truncate: bool = False) -> str | None:
    """Replace line breaks, remove C0/C1 controls, then trim and count code points.

    ``truncate`` is for launch-time normalization: a label that is too long is
    still useful when shortened. Mutating an existing terminal is a deliberate
    operator edit instead, so callers there use the non-truncating form, which
    raises rather than silently accepting a different name.
    """
    if value is None:
        return None
    text = re.sub(r"[\x00-\x1f\x7f-\x9f]", "", " ".join(value.splitlines())).strip()
    if truncate:
        text = text[:DISPLAY_NAME_MAX_LENGTH].rstrip()
    elif len(text) > DISPLAY_NAME_MAX_LENGTH:
        raise ValueError(f"Display name must be at most {DISPLAY_NAME_MAX_LENGTH} characters")
    return text or None
