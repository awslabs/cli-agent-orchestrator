"""Render plugin-controlled text so it is safe to print and bounded in size.

A finding message reaches a terminal through ``click.echo``. A key or name taken from a
plugin's ``mcp.json`` can hold anything JSON can spell, so it is passed through
:func:`escape_and_cap` before it goes into a message (#1893).
"""

from __future__ import annotations

from typing import List

#: The most rendered characters :func:`escape_and_cap` keeps. About one terminal line.
UNTRUSTED_TEXT_LIMIT = 200


def escape_and_cap(text: str, limit: int = UNTRUSTED_TEXT_LIMIT) -> str:
    """Escape what a terminal could act on, and cap the length.

    * Every character ``str.isprintable()`` rejects is written as a backslash escape
      (``\\x1b``, ``\\x9b``, ``\\u202e``, ``\\ud800``, ``\\U000e0001``). That is the C0 and C1
      controls and DEL (so ``ESC [`` and OSC sequences, and the 8-bit CSI ``\\x9b``, cannot
      act on a terminal), the line and paragraph separators U+2028 and U+2029, the
      bidirectional overrides, embeddings and isolates (U+202A-202E, U+2066-2069), the
      marks and zero-width characters (U+200B-200F, U+061C), U+FEFF and every other
      format character, non-ASCII spaces, lone surrogates, private-use and unassigned
      code points. Ordinary printable text, including non-ASCII letters, is returned byte
      for byte. A printable backslash is not doubled, so a literal ``\\x1b`` typed into a
      key reads the same as an escaped ESC.
    * The result holds at most ``limit`` rendered characters, followed by a marker that
      gives the original length. An escape is never cut in half, and a key of a million
      control bytes (four rendered characters each) stops after ``limit``.

    Only the first ``limit`` rendered characters are ever built, so the cost does not grow
    with the size of ``text``.
    """
    rendered: List[str] = []
    used = 0
    for char in text:
        piece = char if char.isprintable() else char.encode("unicode_escape").decode("ascii")
        if used + len(piece) > limit:
            return "".join(rendered) + f"... [cut here; {len(text)} characters in all]"
        rendered.append(piece)
        used += len(piece)
    return "".join(rendered)
