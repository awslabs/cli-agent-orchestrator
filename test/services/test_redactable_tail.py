"""Tests for ``secret_gate.redactable_tail``: where a text that is redacted later may be cut."""

import functools
import re

import pytest

from cli_agent_orchestrator.services import secret_gate
from cli_agent_orchestrator.services.secret_gate import redact_secrets, redactable_tail

VALUE = "Zx9" + "aB3dE5gH7jK1mN2pQ4rS6tU8vW0yC5fG9hL3k"  # 40 mixed-case characters
KEY_ID = "AK" + "IA" + "Q7" * 8


def can_match_a_line_end(pattern: str) -> bool:
    """Whether a pattern source has anything that can match CR or LF. Errs toward yes.

    A dot counts: it matches CR, and with ``(?s:...)`` also LF. So does every escape that
    is not known to be harmless, and every negated class.
    """
    escapes = re.findall(r"\\(.)", pattern, re.DOTALL)
    rest = re.sub(r"\\.", "", pattern, flags=re.DOTALL)
    return bool(set(escapes) - set(".-dwb") or re.search(r"\.|\[\^|[\r\n]", rest))


def repeat(filler: str, length: int) -> str:
    return (filler * length)[:length]


# Texts that end right before a value on a later line. Each bounded gap gets every length
# from 0 to its bound plus 2, and is filled with characters that a pattern can count.
FILLERS = (".", "=", " ", ". ", "\r.", ".\r")
AWS_CONTEXTS = [
    context
    for word in ("secret", "access")
    for filler in FILLERS
    for gap in (repeat(filler, length) for length in range(20 + 3))
    for context in (f"aws{gap}{word}\n", f"aws{word}{gap}\n", f"aws{gap}{word}\r= ")
]
KEY_ID_CONTEXTS = [
    f"{KEY_ID}{repeat(filler, length)}\n" for filler in FILLERS for length in range(15 + 3)
]
# These gaps have no bound. The lengths go past the one where the helper shortens them.
LONG_GAPS = [
    f"{first}{' ' * length}{last}\n{after}"
    for length in (0, 15, 31, 32, 33)
    for first in ("", ":", "= =")
    for last in ("", "=", "=" * 33)
    for after in ("", "=", ": ")
]


def contexts_of(*keywords: str) -> list[str]:
    return [keyword + gap for keyword in keywords for gap in LONG_GAPS]


CONTEXTS = {
    "aws_secret_access_key": (AWS_CONTEXTS, VALUE),
    "aws_secret_access_key-after-a-key-id": (KEY_ID_CONTEXTS, VALUE),
    "aws_secret_access_key-by-name": (contexts_of("SecretAccessKey"), VALUE),
    "bearer_token": (contexts_of("api-key", "token"), VALUE[:20]),
    "secret_assignment": (contexts_of("passwd", "pwd"), VALUE[:8]),
    "bearer_token-short-of-its-length": (contexts_of("token"), VALUE[:14]),
    "secret_assignment-short-of-its-length": (contexts_of("password"), VALUE[:5]),
}

# Every text that can be lost from the front of a match, with every length of the gaps.
LOST = sorted(
    {
        text[:end]
        for text in (
            *(f"aws{'.' * 20}{word}{'.' * 20}" for word in ("secret", "access")),
            *(KEY_ID + "." * 15, "secret_access_key'=", "bearer=", "api_key=", "token="),
            *("password=", "passwd=", "secret=", "pwd="),
        )
        for end in range(len(text) + 1)
    }
)


@functools.lru_cache(maxsize=None)
def shown_after_the_cut(rest: str, value: str) -> bool:
    return value in redact_secrets(redactable_tail(rest.encode(), dropped=True))[0]


@functools.lru_cache(maxsize=None)
def some_text_before_hides(rest: str, value: str) -> bool:
    return any(value not in redact_secrets(lost + rest)[0] for lost in LOST)


class TestRedactableTail:
    VALUE = VALUE
    AFTER = "step ok\nnext line\n"
    # Every way to write the keyword part of the patterns that can cross a line end.
    KEYWORDS = (
        *("bearer", "Bearer", "api_key", "api-key", "APIKEY", "token", "TOKEN"),
        *("password", "passwd", "secret", "pwd", "secret_access_key", "SecretAccessKey"),
        *('secret_accesskey"', "secretaccess_key'", "aws secret", "AWS_ACCESS", "aws x secret y"),
        "aws" + "." * 20 + "access" + "." * 19,
    )

    def test_redactable_tail_knows_every_pattern_that_can_cross_a_line_end(self):
        """If this fails, a pattern changed what ``redactable_tail`` relies on.

        It relies on three facts: no value holds a line end, only blanks, ``:`` and ``=``
        can fill a gap that has no bound, and no keyword part is longer than
        ``_KEYWORD_MAX_CHARS``. ``_LOST_MATCH`` relies on the first two as well. Check them
        for the new pattern, add its keyword to ``_MATCH_STARTS`` in ``secret_gate`` and to
        ``CONTEXTS``, ``LOST`` and ``KEYWORDS`` here, then update this list. The second search
        of ``redact_secrets`` has its own lists in ``secret_gate``. Add the keyword there too:
        to ``_TOKEN_WORDS`` or ``_PASSWORD_WORDS``, from which ``_KEYWORD_AT_END`` and
        ``_KEYWORD_OR_BLANK`` are built.
        """
        found = {
            name: pattern.pattern
            for name, pattern in secret_gate._SECRET_PATTERNS
            if can_match_a_line_end(pattern.pattern) or pattern.flags & re.DOTALL
        }
        assert found == {
            "aws_secret_access_key": (
                r"(?i)(?:aws.{0,20}(?:secret|access).{0,20}['\"=:\s]"
                r"|secret_?access_?key['\"]?\s*[:=]\s*['\"]?)"
                r"(?-i:(?=[A-Za-z0-9/+]{0,39}[a-z])(?=[A-Za-z0-9/+]{0,39}[A-Z])"
                r"[A-Za-z0-9/+]{40}(?![A-Za-z0-9/+]))"
            ),
            "bearer_token": r"(?i)(?:bearer|api[_-]?key|token)[\s:=]+\S{16,}",
            "secret_assignment": r"(?i)(?:password|passwd|secret|pwd)\s*[:=]\s*\S{6,}",
        }
        longest = max(len(keyword) for keyword in self.KEYWORDS)
        assert longest < secret_gate._KEYWORD_MAX_CHARS

    @pytest.mark.parametrize(
        "pattern",
        [
            *(r"(?i)xkey.{0,3}[A-Z0-9]{24}", r"xkey(?s:.{0,3})[A-Z0-9]{24}", r"(?s)xkey.[A-Z]{24}"),
            *(r"xkey\\.[A-Z]{24}", r"xkey\s[A-Z]{24}", r"xkey[^A-Z][A-Z]{24}", "xkey\r?[A-Z]{24}"),
            *(
                r"xkey\t?[A-Z]{24}",
                r"xkey\x0d?[A-Z]{24}",
                r"xkey\015?[A-Z]{24}",
                r"xkey\W[A-Z]{24}",
            ),
        ],
    )
    def test_the_check_above_sees_a_new_pattern_that_can_cross_a_line_end(
        self, monkeypatch, pattern
    ):
        added = [*secret_gate._SECRET_PATTERNS, ("x_key", re.compile(pattern))]
        monkeypatch.setattr(secret_gate, "_SECRET_PATTERNS", added)
        with pytest.raises(AssertionError, match="x_key"):
            self.test_redactable_tail_knows_every_pattern_that_can_cross_a_line_end()

    def test_redactable_tail_knows_every_marker_that_is_a_context(self):
        """A marker can hold a keyword. Then what it replaced is a keyword for the next line.

        The AWS secret pattern runs once, so its own marker is no context for it.
        """
        contexts = {
            name
            for name in secret_gate.pattern_names()
            for value in (VALUE, VALUE[:20])
            if value not in redact_secrets(f"[REDACTED:{name}]\n{value}\n")[0]
        }
        assert contexts == {"aws_access_key", "aws_secret_access_key"}

    @pytest.mark.parametrize("name", CONTEXTS)
    def test_the_cut_agrees_with_redaction_at_every_offset_and_gap(self, name):
        """Never shows what the full text hides, and hides only what some full text hides."""
        contexts, value = CONTEXTS[name]
        hidden = shown = 0
        for context in contexts:
            whole = f"line above\n{context}{value}\n{self.AFTER}"
            begin = len("line above\n")
            last_line_end = max(whole.rfind(end, 0, whole.index(value)) for end in "\r\n")
            hides = value not in redact_secrets(whole)[0]
            for cut in range(begin, last_line_end + 1):
                rest = whole[cut:]
                if shown_after_the_cut(rest, value):
                    shown += 1
                    assert not hides, (context, cut - begin)
                else:
                    hidden += 1
                    # With more line ends before the value, the growing steps can pass it.
                    if len(re.findall(r"[\r\n]+", context)) <= 2:
                        assert some_text_before_hides(rest, value), (context, cut - begin)
        # With only separators before it, a value this long always fits after "token".
        always_hidden = name in ("bearer_token", "aws_secret_access_key-by-name")
        assert hidden and (shown or always_hidden), "the cases must include both answers"

    def test_the_missing_text_can_end_inside_another_value(self):
        """The rest of that value holds a keyword. It is part of the value, so it is none.

        That is so on one line. The next test has the other case.
        """
        for lost, first, second, value in (
            ("token=" + "0" * 16, "token:", "token", VALUE[:20]),
            ("password=" + "0" * 6, "password:", "password=", VALUE[:8]),
        ):
            rest = f"x{first} {'0' * 16}{second}\n{value}\n{self.AFTER}"
            assert value in redact_secrets(rest)[0]
            assert value not in redact_secrets(lost + rest)[0]
            assert redactable_tail(rest.encode(), dropped=True) == self.AFTER

    @pytest.mark.parametrize("above", ["token=\n", "Bearer\r\n", "pwd=\r", "api_key \n\n"])
    @pytest.mark.parametrize(
        "line",
        [
            f"{'0' * 16}token:{'0' * 16}password=",
            f"{'0' * 16}token:{'0' * 16}password=\n" + " " * 300,
            f"password=token:{'0' * 16}pwd:",
            f"{'0' * 16}token: {'0' * 16}secret={'0' * 16}passwd=",
        ],
        ids=["same-value", "gap-below", "keyword-first", "next-value"],
    )
    def test_a_keyword_inside_a_value_counts_below_a_match_over_a_line_end(self, above, line):
        """What is left of the text shows the value. The full text hides it, at every cut."""
        value = VALUE[:8]
        whole = f"{above}{line}\n{value}\n{self.AFTER}"
        assert value not in redact_secrets(whole)[0]
        needed = 0
        for cut in range(1, len(above + line) + 1):
            rest = whole[cut:]
            needed += value in redact_secrets(rest)[0]
            assert value not in redact_secrets(redactable_tail(rest.encode(), dropped=True))[0], cut
        assert needed, "the case must include a cut where the rest alone shows the value"

    def test_a_keyword_inside_a_value_does_not_count_below_ordinary_text(self):
        """The missing text can not reach it, so nothing more than the first line goes."""
        kept = f"step ok\n{'0' * 16}token:{'0' * 16}password=\n{VALUE[:8]}\n{self.AFTER}"
        data = f"rest of a line\n{kept}".encode()
        assert redactable_tail(data, dropped=True) == kept
        at_value = data.index(VALUE[:8].encode())
        shown = f"{VALUE[:8]}\n{self.AFTER}"
        assert redactable_tail(data, at_value, dropped=True) == shown
        # The same line at the start of what is left: a match above it could reach the value.
        below = data[data.index(b"0" * 16) :]
        assert redactable_tail(below, dropped=True) == self.AFTER
        # With nothing missing, there is no such match.
        start = below.index(VALUE[:8].encode())
        assert redactable_tail(below, start, dropped=False) == shown

    def test_only_a_text_that_misses_nothing_keeps_its_first_line(self):
        text = "first\nsecond\n"
        assert redactable_tail(text.encode(), dropped=False) == text
        assert redactable_tail(b"one line", dropped=False) == "one line"
        assert redactable_tail(text.encode(), dropped=True) == "second\n"
        assert redactable_tail(text.encode(), 1, dropped=False) == "second\n"

    @pytest.mark.parametrize("keyword", KEYWORDS)
    @pytest.mark.parametrize("gap", ["\n", ":\n", " = \r\n", "=\r", ":\n\n \n", "\u200b=\u00a0\n"])
    def test_a_value_is_dropped_wherever_the_missing_text_ends(self, keyword, gap):
        # The long value also fits the AWS pattern, which allows any text after its keyword.
        for value in (self.VALUE, self.VALUE[:20]):
            whole = f"{keyword}{gap}{value}\n"
            if value in redact_secrets(whole + self.AFTER)[0]:
                continue
            for missing in range(len(keyword + gap)):
                data = (whole[missing:] + self.AFTER).encode()
                tail = redactable_tail(data, dropped=True)
                assert value not in redact_secrets(tail)[0], missing
                assert tail.endswith("next line\n"), missing

    def test_the_gap_can_be_longer_than_the_context(self):
        data = ("\n" * 5_000 + self.VALUE + "\n" + self.AFTER * 500).encode()
        for start in (0, 1, 4_000, 5_000):
            tail = redactable_tail(data, start, dropped=True)
            assert self.VALUE not in tail and tail.endswith(self.AFTER * 100)

    @pytest.mark.parametrize("blank", ["\u00a0", "\u3000", "\u200b", "\U000e0020"], ids=ascii)
    def test_the_missing_text_can_end_inside_a_multi_byte_separator(self, blank):
        # The short value fits only the patterns that allow no other text after the keyword.
        for value in (self.VALUE, self.VALUE[:20]):
            data = (blank + "\n" + value + "\n" + self.AFTER).encode()
            for missing in range(len(blank.encode()) + 1):
                assert redactable_tail(data[missing:], dropped=True) == self.AFTER

    def test_a_cut_moves_past_a_value_that_the_context_gives_away(self):
        data = f"plain\ntoken:\n{self.VALUE}\n{self.AFTER}".encode()
        for dropped in (True, False):
            start = data.index(self.VALUE.encode())
            assert redactable_tail(data, start, dropped=dropped) == self.AFTER

    def test_a_short_text_keeps_its_end_after_many_unsafe_cuts(self):
        """The growing step used to jump past the end of a short text."""
        for rows in range(1, 120):
            data = ("=\n" * rows + f"{VALUE}\n{self.AFTER}").encode()
            assert redactable_tail(data, dropped=True).endswith("next line\n"), rows

    def test_ordinary_text_loses_only_the_cut_line(self):
        data = b"rest of a line\nsecond\nthird\n"
        assert redactable_tail(data, dropped=True) == "second\nthird\n"
        assert redactable_tail(data, 15, dropped=True) == "second\nthird\n"
        assert redactable_tail(data, 16, dropped=True) == "third\n"

    @pytest.mark.parametrize("data", [b"", b"one line", b"one line\n"])
    def test_nothing_is_left_of_a_single_line(self, data):
        assert redactable_tail(data, dropped=True) == ""
