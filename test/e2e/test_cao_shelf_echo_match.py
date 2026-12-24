"""The Shelf e2e reply check reads the raw terminal output that Claude Code draws.

Claude Code puts a cursor move, not a space, after "ECHO:". The check looked for the plain
text "ECHO: <marker>", so it never matched, and the e2e test timed out after 90 s although
the reply was on the screen.
"""

from test.e2e.test_cao_shelf_claude_code import _echoed

MARKER = "shelf-ask-0bb31eadb4db4513a3bc8ac946f9bf4e"


def test_a_cursor_move_after_the_colon_is_matched():
    raw = "●\x1b[3G\x1b[39mECHO:\x1b[9G" + MARKER + "\r\x1b[2B"
    assert _echoed(raw, MARKER)


def test_a_plain_space_is_matched():
    assert _echoed("ECHO: " + MARKER, MARKER)


def test_another_marker_is_not_matched():
    assert not _echoed("ECHO:\x1b[9Gshelf-ask-other", MARKER)
    assert not _echoed(MARKER, MARKER)
