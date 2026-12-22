"""``escape_and_cap`` renders the key path in the non-finite finding safely and bounded (#1893).

The helper is imported inside each test, so a base without it fails these tests one by
one rather than breaking the collection of the whole file.
"""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
AUDIT_SCRIPT = (
    REPO_ROOT / "skills" / "cao-agent-plugin-audit" / "scripts" / "validate_agent_plugin.py"
)


def _implementations() -> list:
    def cao(text: str, **kwargs) -> str:
        from cli_agent_orchestrator.agent_plugins.untrusted_text import escape_and_cap

        return escape_and_cap(text, **kwargs)

    def audit(text: str, **kwargs) -> str:
        spec = importlib.util.spec_from_file_location("_audit_validator_text", AUDIT_SCRIPT)
        assert spec is not None and spec.loader is not None
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module._escape_and_cap(text, **kwargs)

    return [pytest.param(cao, id="cao"), pytest.param(audit, id="audit-script")]


@pytest.fixture(params=_implementations())
def escape(request):
    return request.param


# Characters whose raw bytes would change how the message displays: controls, separators,
# bidirectional and zero-width marks, surrogates.
_HOSTILE = (
    [chr(c) for c in range(0x00, 0x20)]  # C0 controls, including ESC, BEL, CR, LF
    + ["\x7f"]  # DEL
    + [chr(c) for c in range(0x80, 0xA0)]  # C1 controls, including 8-bit CSI and OSC
    + ["\u0085", "\u2028", "\u2029"]  # NEL and the line and paragraph separators
    + [chr(c) for c in range(0x202A, 0x202F)]  # bidi embeddings and overrides
    + [chr(c) for c in range(0x2066, 0x206A)]  # bidi isolates
    + [chr(c) for c in range(0x200B, 0x2010)]  # zero-width, joiners, LRM and RLM
    + ["\ufeff", "\u061c", "\u00ad", "\u2060", "\u00a0", "\u3000"]  # BOM, ALM, soft hyphen...
    + ["\ud800", "\udfff", "\U000e0001", "\ue000"]  # surrogates, a tag, private use
)

_PRINTABLE = [
    "mcp.json.mcpServers.demo.timeout",
    "clé",
    "値段 [0]",
    "naïve – dash",
    "a\\x1b literal backslash text",
    "emoji 🙂",
    "",
    " ",
]


@pytest.mark.parametrize("char", _HOSTILE, ids=lambda c: f"U+{ord(c):04X}")
def test_every_hostile_character_is_written_as_an_escape(escape, char):
    rendered = escape(f"a{char}b")
    assert rendered.isprintable(), ascii(rendered)
    assert rendered.startswith("a\\") and rendered.endswith("b")
    assert char not in rendered
    rendered.encode("utf-8")  # a lone surrogate would raise here


@pytest.mark.parametrize("text", _PRINTABLE)
def test_printable_text_is_returned_byte_for_byte(escape, text):
    assert escape(text) == text


def test_the_osc_52_example_reads_as_text(escape):
    assert escape("x\x1b]52;c;QUFB\x07") == "x\\x1b]52;c;QUFB\\x07"


def test_a_short_text_is_not_marked(escape):
    assert escape("k" * 200) == "k" * 200
    assert "cut here" not in escape("k" * 200)


def test_one_character_over_the_limit_is_cut_and_marked(escape):
    rendered = escape("k" * 201)
    assert rendered.startswith("k" * 200 + "...")
    assert "201 characters in all" in rendered


def test_an_escape_is_never_cut_in_half(escape):
    # 199 printable characters leave room for one more, but not for a four-character escape.
    rendered = escape("k" * 199 + "\x1b" + "tail")
    assert rendered.startswith("k" * 199 + "... ")
    assert "\\x1" not in rendered


@pytest.mark.parametrize("fill", ["k", "\x1b", "\u202e", "\ud800", "\U000e0001"])
def test_a_megabyte_is_bounded_and_cheap(escape, fill):
    rendered = escape(fill * 1_000_000)
    assert len(rendered) < 260
    assert "1000000 characters in all" in rendered
    assert rendered.isprintable()


def test_a_custom_limit_applies(escape):
    assert escape("abcdef", limit=3).startswith("abc...")
