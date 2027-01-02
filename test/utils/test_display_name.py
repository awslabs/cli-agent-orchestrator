"""Tests for terminal display-name normalization."""

import pytest

from cli_agent_orchestrator.utils.display_name import normalize_display_name


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (None, None),
        ("", None),
        ("   ", None),
        ("  Toast  ", "Toast"),
        ("Toast\nworker", "Toast worker"),
        ("To\x00ast\x7f", "Toast"),
    ],
)
def test_normalize_display_name(raw, expected):
    assert normalize_display_name(raw) == expected


def test_launch_form_truncates_to_64_code_points():
    assert normalize_display_name("😀" * 65, truncate=True) == "😀" * 64


def test_edit_form_rejects_more_than_64_code_points():
    with pytest.raises(ValueError, match="at most 64"):
        normalize_display_name("x" * 65)
