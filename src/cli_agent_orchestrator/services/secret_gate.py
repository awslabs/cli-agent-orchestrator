"""Credential pattern gate for memory writes and archive export.

Pure module — no I/O, no logging, no state. ``scan_for_secrets`` matches
the supplied content against a fixed, ordered list of named regexes and
returns the NAME of the first matching pattern (or ``None`` if clean).
``redact_secrets`` replaces every match of every pattern with a
``[REDACTED:<name>]`` marker for the export ``--redact`` path (#345, D5).
``redact_secrets_with_acceptances`` is the same cascade with a per-finding
allowlist: a match whose ``(pattern name, sha256 of the matched span)`` pair
is accepted passes raw, every other match is redacted (#644 AC10, the vault
``secret_gate: "warn"`` chokepoint in ``services/vault/reader.py``).

``scan_for_secrets`` is used ONLY to reject credentials on
``scope="federated"`` writes — the machine-wide shared tier. This is a
heuristic deny-list, not entropy scoring; it errs toward catching common
credential shapes.
"""

import bisect
import hashlib
import itertools
import re
import unicodedata
from dataclasses import dataclass
from typing import (
    Any,
    Collection,
    Dict,
    Iterable,
    Iterator,
    List,
    Optional,
    Pattern,
    Sequence,
    Tuple,
)

# Ordered (name, compiled_regex) pairs. First match wins, so ordering is
# stable and reproducible across calls. No entropy scoring. Vendor-specific
# shapes come before the generic assignment patterns so the returned name is
# the most specific one that applies.
_SECRET_PATTERNS: List[Tuple[str, Pattern[str]]] = [
    # AWS access key IDs — long-lived (AKIA) and temporary/STS (ASIA).
    ("aws_access_key", re.compile(r"(?:AKIA|ASIA)[0-9A-Z]{16}")),
    # AWS secret access keys: 40 base64 chars with an ``aws ... secret|access``
    # context nearby (the gitleaks shape) or a ``SecretAccessKey`` key as in
    # STS/IAM JSON responses. A bare 40-char match would also hit every 40-hex
    # git SHA, so context is required, and the run must mix upper and lower
    # case so a 40-digit id or a lowercase hex digest near the word "aws" does
    # not fire.
    (
        "aws_secret_access_key",
        re.compile(
            r"(?i)(?:aws.{0,20}(?:secret|access).{0,20}['\"=:\s]"
            r"|secret_?access_?key['\"]?\s*[:=]\s*['\"]?)"
            # (?-i:...) turns case-folding back off: the mixed-case lookaheads
            # are meaningless under the leading (?i).
            r"(?-i:(?=[A-Za-z0-9/+]{0,39}[a-z])(?=[A-Za-z0-9/+]{0,39}[A-Z])"
            r"[A-Za-z0-9/+]{40}(?![A-Za-z0-9/+]))"
        ),
    ),
    # PEM-encoded private keys (RSA / EC / OPENSSH / generic).
    (
        "pem_private_key",
        re.compile(r"-----BEGIN (?:RSA |EC |OPENSSH |)?PRIVATE KEY-----"),
    ),
    # Anthropic API keys.
    ("anthropic_api_key", re.compile(r"sk-ant-[A-Za-z0-9_-]{20,}")),
    # OpenAI keys: project / service-account / admin prefixes, and the legacy
    # form whose middle carries the fixed ``T3BlbkFJ`` marker.
    (
        "openai_api_key",
        re.compile(
            r"sk-(?:proj|svcacct|admin)-[A-Za-z0-9_-]{20,}"
            r"|sk-[A-Za-z0-9]{20}T3BlbkFJ[A-Za-z0-9]{20}"
        ),
    ),
    # GitHub fine-grained personal access tokens (fixed 22 + 59 segment shape).
    ("github_fine_grained_pat", re.compile(r"github_pat_[A-Za-z0-9]{22}_[A-Za-z0-9]{59}")),
    # GitHub classic PATs (ghp_), OAuth (gho_), user-to-server (ghu_),
    # server-to-server (ghs_) and refresh (ghr_) tokens.
    ("github_pat", re.compile(r"gh[posur]_[A-Za-z0-9]{36,}")),
    # GitLab personal access tokens.
    ("gitlab_pat", re.compile(r"glpat-[A-Za-z0-9_-]{20,}")),
    # CAO workflow run tokens (``security/run_tokens.py``, issue #829): the
    # ``cao-run-`` prefix and 32 random bytes as base64url, which is 43
    # characters. A script that prints its environment or the token puts it on
    # stderr, and the stderr tail is stored with a failed run. The prefix and
    # the length are repeated here, not imported, because this module imports
    # nothing from the rest of CAO; a test compares them with ``run_tokens``.
    ("cao_run_token", re.compile(r"cao-run-[A-Za-z0-9_-]{43}")),
    # Slack bot / user / refresh / session tokens (``xox?-``) and app-level
    # tokens (``xapp-``, which represent the app across installations). Every
    # issued form has a numeric segment right after the prefix (a bot token
    # is ``xoxb-`` then digits then ``-``; an app-level token is ``xapp-``
    # then a digit then ``-A0`` and the app id), which keeps documentation
    # paths such as ``/xoxb-example-token`` out.
    ("slack_token", re.compile(r"(?:xox[abeprs]|xapp)-[0-9]+-[A-Za-z0-9-]{10,}")),
    # JSON Web Tokens: header and payload are base64url JSON objects, so both
    # begin with ``eyJ``; the three-part dotted shape keeps prose out.
    (
        "jwt",
        re.compile(r"eyJ[A-Za-z0-9_-]{10,}\.eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}"),
    ),
    # Bearer / api-key / token assignments with a long value. The separator
    # may be ':'/'=' OR whitespace, so the canonical HTTP header form
    # 'Authorization: Bearer <token>' (Bearer followed by a space) is caught.
    (
        "bearer_token",
        re.compile(r"(?i)(?:bearer|api[_-]?key|token)[\s:=]+\S{16,}"),
    ),
    # Generic secret/password assignments.
    (
        "secret_assignment",
        re.compile(r"(?i)(?:password|passwd|secret|pwd)\s*[:=]\s*\S{6,}"),
    ),
]


# Characters that render as nothing. A credential with one of them inside its
# prefix (``AK\u200bIA...``) reads as a key to a human and to the consumer that
# eventually uses it, while defeating every pattern above. The set is the
# whole Unicode ``Cf`` (format) category rather than a hand-picked few: the
# zero-width space/joiners, word joiner and BOM, but also the bidi marks
# (U+200E/F, U+202A-E, U+2066-9), the soft hyphen (U+00AD), the invisible
# operators (U+2061-4) and the tag characters, any one of which splits a prefix
# just as well. Added on top: the variation selectors (U+FE00-F,
# U+E0100-E01EF) and the combining grapheme joiner (U+034F), which are marks
# by category but invisible in practice. Other combining marks (accents) are
# NOT included: they are visible and belong to the text they modify.
# ``scan_for_secrets`` judges the content with these removed. ``redact_secrets``
# removes them only from inside spans that match once they are gone, so a
# U+200D joining an emoji sequence elsewhere in the same string survives.
# The Cf category as of Unicode 16.0.0, frozen. ``unicodedata`` reports the
# category of the interpreter's own tables, and those lag: Python 3.10 ships
# Unicode 13 and 3.11 ships 14, so on them U+0890/U+0891 (Arabic pound and
# piastre marks, 14.0) and U+13439-U+1343F (Egyptian hieroglyph format controls,
# 15.0) are "unassigned" and would pass through, while any newer interpreter and
# every terminal already treats them as format characters. Which code point an
# attacker can hide behind must not depend on which Python the server runs, so
# this table is the floor and the live category is unioned on top of it.
_FORMAT_CONTROL_RANGES: Tuple[Tuple[int, int], ...] = (
    (0x00AD, 0x00AD),
    (0x0600, 0x0605),
    (0x061C, 0x061C),
    (0x06DD, 0x06DD),
    (0x070F, 0x070F),
    (0x0890, 0x0891),
    (0x08E2, 0x08E2),
    (0x180E, 0x180E),
    (0x200B, 0x200F),
    (0x202A, 0x202E),
    (0x2060, 0x2064),
    (0x2066, 0x206F),
    (0xFEFF, 0xFEFF),
    (0xFFF9, 0xFFFB),
    (0x110BD, 0x110BD),
    (0x110CD, 0x110CD),
    (0x13430, 0x1343F),
    (0x1BCA0, 0x1BCA3),
    (0x1D173, 0x1D17A),
    (0xE0001, 0xE0001),
    (0xE0020, 0xE007F),
)


def _invisible_character_class() -> str:
    # Start from the frozen table above, then add whatever the running
    # interpreter's tables call Cf, so a newer Unicode release is picked up
    # on a newer Python without waiting for this table to be updated. Every Cf
    # code point lives in planes 0 and 1 (BMP and SMP: bidi and zero-width
    # controls, Kaithi and Egyptian hieroglyph format controls, musical and
    # shorthand format controls) or in the plane-14 tag block, so planes 0-1 are
    # enumerated at import (~13 ms) and plane 14 is covered by the table, since
    # iterating the whole code space costs ~120 ms. A test compares the class
    # against the live category over the full range so a Unicode update that
    # adds a format character elsewhere fails loudly.
    code_points = [cp for lo, hi in _FORMAT_CONTROL_RANGES for cp in range(lo, hi + 1)]
    code_points += [cp for cp in range(0x20000) if unicodedata.category(chr(cp)) == "Cf"]
    # Invisible by rendering rather than by category: the combining grapheme
    # joiner and the variation selectors (Mn).
    code_points += [0x034F]
    code_points += list(range(0xFE00, 0xFE10))
    code_points += list(range(0xE0100, 0xE01F0))
    return "".join(f"\\U{cp:08x}" for cp in sorted(set(code_points)))


_INVISIBLE = re.compile(f"[{_invisible_character_class()}]")


def _has_invisible(content: str) -> bool:
    """Whether ``content`` holds any character of the invisible class.

    The class search is a character class with one entry per code point and
    costs about 1.5 ms per 7.5 KB, which every vault load used to pay. Every
    code point in the class is above U+007F (the lowest is the soft hyphen,
    U+00AD; a test pins this), so ASCII text is answered by ``str.isascii``,
    a flag check, and the search runs only on text that could contain one.
    """
    return not content.isascii() and _INVISIBLE.search(content) is not None


_NON_ASCII = re.compile(r"[^\x00-\x7f]+")


def _strip_invisible(content: str) -> str:
    if content.isascii():
        return content
    # The invisible class is slow to test and holds no ASCII, so only the other runs are searched.
    return _NON_ASCII.sub(lambda run: _INVISIBLE.sub("", run[0]), content)


def _strip_invisible_inside_matches(content: str) -> str:
    """Drop invisible characters that sit inside a credential, and only those.

    Patterns are run over a copy with the invisible characters removed; every
    match span is mapped back to the original string and the invisible
    characters within that span are removed. Invisible characters outside every
    span are kept.
    """
    kept: List[str] = []
    index_map: List[int] = []
    for i, ch in enumerate(content):
        if not _INVISIBLE.match(ch):
            kept.append(ch)
            index_map.append(i)
    stripped = "".join(kept)
    drop: set[int] = set()
    for _name, pattern in _SECRET_PATTERNS:
        for m in pattern.finditer(stripped):
            if m.end() <= m.start():
                continue
            lo, hi = index_map[m.start()], index_map[m.end() - 1]
            drop.update(j for j in range(lo, hi + 1) if _INVISIBLE.match(content[j]))
    if not drop:
        return content
    return "".join(ch for j, ch in enumerate(content) if j not in drop)


# What follows finds the values that a match before them hides from the patterns.
#
# A value can end in a keyword: in a list of names such as ``prod/db/api_token``, each name is
# the value of the one before. The match for one name uses its keyword up, so the value on the
# next line has none, and whether it is redacted depends on the lines before it. The rule is:
# if a value is redacted when the text starts at the line of its keyword, it is redacted in any
# longer text. ``_matches_from_later_lines`` finds what the cascade misses for that.
#
# INVARIANT: what is hidden is the UNION of the spans of the cascade and the spans added here, so
# every character that the cascade alone hides is hidden, and the vault serves a text only if
# both serve it. A fault in this search can hide too much. It can not show what the cascade hides.
#
# KNOWN LIMIT: a value can be long enough, or be cut off from what follows, only because of an
# invisible character in it, in its keyword, or next to it. A match before it can remove that
# character. Or the character makes the value just before it, on the same line, long enough to use
# its keyword up. The cascade has the same limit, and this search does not read the text in a
# second way to get around it. An invisible character anywhere else makes no difference.
_AWS_SECRET_NAME = "aws_secret_access_key"
_AWS_SECRET_REACH = 50  # the most characters from "aws" to the value: 3 + 20 + 6 + 20 + 1
# The marker of a key ID is the context of an AWS secret after it. This has the length of a key ID.
_KEY_ID_NAME, _KEY_ID = _SECRET_PATTERNS[0]
_KEY_ID_CONTEXT = "aws_access_key]".rjust(20, "[")
_TOKEN_WORDS = r"(?:bearer|api[_-]?key|token)"
_PASSWORD_WORDS = r"(?:password|passwd|secret|pwd)"
# For the patterns whose value goes on to the next blank: their keyword at the end of a match,
# with the start of its separator. Add a new pattern of that kind here.
_KEYWORD_AT_END = {
    "bearer_token": re.compile(rf"(?i){_TOKEN_WORDS}[:=]*\Z"),
    "secret_assignment": re.compile(rf"(?i){_PASSWORD_WORDS}[:=]*\Z"),
}
# A keyword with the blanks its separator needs, or else one blank.
_KEYWORD_OR_BLANK = re.compile(rf"(?i)({_TOKEN_WORDS}\s|{_PASSWORD_WORDS}\s+[:=])|\s")
_LINE_BREAK = re.compile(r"[\r\n]")
_PATTERN_ORDER = {name: i for i, (name, _pattern) in enumerate(_SECRET_PATTERNS)}

# ``(start, end)`` and ``(start, end, pattern name)``, offsets into a text.
_Range = Tuple[int, int]
_Found = Tuple[int, int, str]


def _overlapping_matches(name: str, pattern: Pattern[str], text: str) -> Iterator[_Range]:
    """The matches of a pattern that can cross a line end, also those that start inside another.

    Not every position is tried: that is quadratic on a long value full of keywords. A value
    goes on to the next blank, so a keyword inside it leads to the same end, unless only ``:``
    and ``=`` follow. An AWS secret has a fixed length, and its context a longest one. ``start + 1``
    is for a changed pattern: the search must always move on.
    """
    at = 0
    while (match := pattern.search(text, at)) is not None:
        start, end = match.span()
        yield start, end
        if name == _AWS_SECRET_NAME:
            at = max(start + 1, end + 1 - _AWS_SECRET_REACH)
        else:
            keyword = _KEYWORD_AT_END[name].search(text, start + 1, end)
            at = keyword.start() if keyword else end


def _matches_from_later_lines(
    text: str,
    hidden: Iterable[_Range],
    stripped: Iterable[_Range] = (),
    invisible: Sequence[int] = (),
) -> List[_Found]:
    """The matches in ``text`` when it starts at a line that begins inside a ``hidden`` range.

    ``text`` has no invisible characters. ``invisible`` holds the places where the content still
    has some. The cascade can not see a match with one inside, so for such a match the ranges in
    ``stripped`` count as well: those of the step that removes these characters. With no line end
    in any range there is nothing to find: the result is the same from every line start.
    """
    # Each entry: start, end, pattern. An entry with no pattern is the rest of a hidden range
    # after its first line end, and one with a blank that of a stripped range.
    found = [
        (line_end.end(), end, "")
        for start, end in hidden
        if (line_end := _LINE_BREAK.search(text, start, end)) is not None
    ]
    found += (
        (line_end.start(), end, " ")
        for start, end in stripped
        if (line_end := _LINE_BREAK.search(text, start, end)) is not None
    )
    if not found:
        return []
    joined: List[_Range] = []  # matches that hold a blank, which their marker does not
    text_with_contexts = _KEY_ID.sub(_KEY_ID_CONTEXT, text)
    for name, pattern in _SECRET_PATTERNS:
        if name == _AWS_SECRET_NAME:
            spans = list(_overlapping_matches(name, pattern, text_with_contexts))
            joined += spans
        elif name not in _KEYWORD_AT_END and name != _KEY_ID_NAME:
            spans = [match.span() for match in pattern.finditer(text)]
            if name == "pem_private_key":
                joined += spans
        else:
            continue
        found += ((start, end, name) for start, end in spans)
    # A value goes on over a marker. Only the blanks that a keyword needs stay blanks.
    parts: List[str] = []
    last = 0
    for start, end in _merged(joined):
        parts.append(text_with_contexts[last:start])
        parts.append(
            _KEYWORD_OR_BLANK.sub(lambda blank: blank[1] or "\0", text_with_contexts[start:end])
        )
        last = end
    text_with_markers = "".join((*parts, text_with_contexts[last:]))
    for name, pattern in _SECRET_PATTERNS:
        if name in _KEYWORD_AT_END:
            spans = list(_overlapping_matches(name, pattern, text_with_markers))
            found += ((start, end, name) for start, end in spans)

    # Keep what starts in a hidden range after its first line end, or in a match kept before.
    kept: List[_Found] = []
    reach = stripped_reach = 0
    over = (0, "")  # of the other matches, the one with the last end: it can go over a line end
    for start, end, name in sorted(found):
        if not name:
            if over[0] > start:
                kept.append((start, *over))
            reach = max(reach, end)
        elif name == " ":
            stripped_reach = max(stripped_reach, end)
        elif start < reach or (
            start < stripped_reach
            and bisect.bisect_right(invisible, start) < bisect.bisect_left(invisible, end)
        ):
            kept.append((start, end, name))
            reach = max(reach, end)
        else:
            over = max(over, (end, name))
    return kept


def _merged(ranges: Iterable[_Range]) -> List[_Range]:
    """The ranges in order, with those that overlap or touch made one."""
    merged: List[_Range] = []
    for start, end in sorted(ranges):
        if merged and start <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], end))
        else:
            merged.append((start, end))
    return merged


# A parsed document carries context in its STRUCTURE that the text patterns
# cannot see once a key and its value are scanned separately. An STS or IAM
# response puts a bare 40-character secret under ``SecretAccessKey``; a
# ``{"password": "correct horse battery"}`` pair is what the text pattern
# ``password: <value>`` would catch in prose; an environment entry puts the
# key name under ``name`` and the secret under a sibling ``value``. All three
# are recognised here by key. The AWS shape is matched explicitly, keeping the
# text pattern's deliberate refusal to match a context-free 40-character run
# (every 40-hex git SHA would fire); every other key is judged by rendering
# the pair as ``key: value`` and asking whether the text patterns fire on the
# pair when they fire on neither half alone.
_AWS_SECRET_KEY_NAMES = re.compile(r"(?i)^(?:aws_?)?secret_?access_?key$")
_AWS_SECRET_VALUE = re.compile(
    r"(?=[A-Za-z0-9/+]{0,39}[a-z])(?=[A-Za-z0-9/+]{0,39}[A-Z])[A-Za-z0-9/+]{40}\Z"
)
_ENTRY_NAME_KEYS = frozenset({"name", "Name", "key", "Key"})
_ENTRY_VALUE_KEYS = frozenset({"value", "Value"})


def _keyed_secret_name(key: Any, value: Any) -> Optional[str]:
    """Pattern name when ``value`` is a credential that only its ``key`` gives away.

    ``None`` when the value is clean on its own terms (nothing to add), when
    the value already matches by itself (the leaf scan handles it), or when
    the key is not a credential name. Fail-closed: a ``{"pwd": "/some/path"}``
    pair reads as a password assignment here just as ``pwd: /some/path`` does
    in prose, and is redacted.
    """
    if not (isinstance(key, str) and isinstance(value, str)):
        return None
    if _AWS_SECRET_KEY_NAMES.match(_strip_invisible(key)) and _AWS_SECRET_VALUE.match(
        _strip_invisible(value)
    ):
        return "aws_secret_access_key"
    if scan_for_secrets(value) is not None or scan_for_secrets(key) is not None:
        return None
    return scan_for_secrets(f"{key}: {value}")


def _entry_secret_name(node: Dict[Any, Any]) -> Optional[str]:
    """Pattern name when ``node`` is a ``{name: <secret key name>, value: <secret>}`` entry."""
    names = [node[k] for k in _ENTRY_NAME_KEYS if k in node]
    values = [node[k] for k in _ENTRY_VALUE_KEYS if k in node]
    for name in names:
        for value in values:
            hit = _keyed_secret_name(name, value)
            if hit:
                return hit
    return None


def scan_for_secrets(content: str) -> Optional[str]:
    """Return the NAME of the first credential pattern that matches.

    Returns ``None`` when no pattern matches. The caller must not echo the
    matched bytes — only the returned pattern name is safe to log.

    The content is judged with every invisible character removed, so a
    credential split by one is still a credential. The cost is a rare false
    positive: two innocent runs that a bidi mark or soft hyphen kept apart can
    read as one key once joined (``AKIA<RLM>ABCDEF1234567890``). Every caller
    of this gate refuses a write or an export on a hit (federated memory, the
    vault, archive import/export, graph export) and names the pattern, never
    the bytes, so the trade is taken in the fail-closed direction.
    """
    if not content:
        return None
    content = _strip_invisible(content)
    for name, pattern in _SECRET_PATTERNS:
        if pattern.search(content):
            return name
    return None


def find_secret_matches(content: str) -> List[Tuple[str, int, str]]:
    """Every match: its pattern, the number of its first line, and the whole lines it is on.

    The lines are what decides whether a match is the same as one in another version of a text.
    A private key is matched by its header alone, so its lines go on to the end of the key. They
    hold the secret: compare them, and never show or keep them. Further matches of one pattern
    inside the same lines are left out.
    """
    content = _strip_invisible(content)
    matches: List[Tuple[str, int, str]] = []
    spans = {
        name: [match.span() for match in pattern.finditer(content)]
        for name, pattern in _SECRET_PATTERNS
    }
    for start, end, name in _matches_from_later_lines(content, sum(spans.values(), [])):
        spans[name].append((start, end))
    for name, pattern_spans in spans.items():
        line, counted, covered = 1, 0, -1
        for match_start, end in sorted(pattern_spans):
            if end <= covered:
                continue
            if name == "pem_private_key":
                closing = content.find("-----END", end)
                end = closing if closing >= 0 else len(content)
            start = content.rfind("\n", 0, match_start) + 1
            stop = content.find("\n", end)
            covered = stop if stop >= 0 else len(content)
            line += content.count("\n", counted, start)
            counted = start
            matches.append((name, line, content[start:covered]))
    return matches


def scan_json_for_secrets(node: Any) -> Optional[str]:
    """:func:`scan_for_secrets` over a parsed JSON document, structure included.

    Every string (keys and values) is scanned as text, and the key context a
    serialised scan loses is applied on the way down: a 40-character value
    under a ``SecretAccessKey`` key, or the ``value`` of a
    ``{name: AWS_SECRET_ACCESS_KEY, value: ...}`` entry, is a hit. Callers that
    have a parsed document should scan it here rather than ``json.dumps`` it
    first: ``json.dumps`` defaults to ``ensure_ascii=True``, which turns an
    invisible character into the six ASCII bytes ``\\u200b`` before the gate
    can strip it, and escapes quotes that the context patterns rely on.
    """
    if isinstance(node, str):
        return scan_for_secrets(node)
    if isinstance(node, dict):
        hit = _entry_secret_name(node)
        if hit:
            return hit
        for key, value in node.items():
            hit = _keyed_secret_name(key, value) or scan_json_for_secrets(key)
            if hit:
                return hit
            hit = scan_json_for_secrets(value)
            if hit:
                return hit
        return None
    if isinstance(node, list):
        for value in node:
            hit = scan_json_for_secrets(value)
            if hit:
                return hit
    return None


def redact_secrets(content: str) -> Tuple[str, List[str]]:
    """Replace every match of every pattern with ``[REDACTED:<name>]``.

    Returns ``(redacted_text, fired)`` where ``fired`` is the list of
    pattern names that matched at least once, in ``_SECRET_PATTERNS``
    order, deduplicated. The caller must not echo the original matched
    bytes — only the redacted text and pattern names are safe to emit.

    Redaction cascades: patterns run in sequence over the already-redacted
    text, so a later pattern may re-match an earlier ``[REDACTED:<name>]``
    marker and ``fired`` can include a pattern that only matched a marker.
    This is fail-safe — it never leaks original bytes.

    Earlier lines never make a value visible: if a value is redacted when the text starts at
    the line of its keyword, it is redacted in any longer text too. For that, a second search
    adds spans to those of the cascade (see ``_matches_from_later_lines``). All that the cascade
    hides stays hidden. Spans that overlap become one marker, and ``fired`` also holds the
    pattern of each span that was added.

    Invisible characters inside a credential are removed so the pattern can
    match the whole token; invisible characters anywhere else are kept.
    """
    if not content:
        return content, []
    invisible = _has_invisible(content)
    if invisible:
        # An invisible character may be hiding a credential from the patterns;
        # remove the ones inside any such credential so the cascade sees,
        # and redacts, the whole token. Invisible characters elsewhere stay.
        content = _strip_invisible_inside_matches(content)
    text, fired = _cascade(content)
    if not fired:
        # Then the second search finds nothing either. A match in the text without its invisible
        # characters has none left inside, so the cascade finds it too. A test checks this.
        return text, fired
    # A marker holds no line end. If none is gone, the second search has nothing to add, unless
    # its own reading, without the invisible characters that are left, differs.
    if (invisible and _has_invisible(content)) or any(
        text.count(end) < content.count(end) for end in "\r\n"
    ):
        return SecretFingerprints(content).redacted()
    return text, fired


def _cascade(content: str) -> Tuple[str, List[str]]:
    """The cascade alone. ``SecretFingerprints`` runs the same one and keeps its spans."""
    fired: List[str] = []
    for name, pattern in _SECRET_PATTERNS:
        content, count = pattern.subn(f"[REDACTED:{name}]", content)
        if count:
            fired.append(name)
    return content, fired


# What ``redactable_tail`` knows about the patterns above. A value never holds a line
# end, so a match can cross one only before its value, and three patterns allow that:
# ``aws_secret_access_key``, ``bearer_token`` and ``secret_assignment``. The tests in
# ``test_redactable_tail.py`` say what to check here when a pattern is added or changed.
_LINE_END = re.compile(rb"[\r\n]+")
_UTF8_CONTINUATION = bytes(range(0x80, 0xC0))
_NOT_SEPARATOR = re.compile(r"[^\s:=]")  # what no pattern allows between keyword and value
_SEPARATORS_AT_END = re.compile(r"[\s:=]+\Z")
_KEYWORD_MAX_CHARS = 64  # more than the keyword part of any pattern
_GAP_MAX_CHARS = 32  # more than any bounded gap, and than the shortest value of a keyword
# Every start of these is a text that a cut can remove from the front of a match. The gaps
# are left empty, because the text after the cut can then use all of their length. The "="
# stands for a cut after the separator, and the zeros for a cut inside a value: a keyword in
# the rest of that value is then part of it, and on the same line it is none. One of each is
# enough. What such a match hides on a later line is checked with ``_LOST_MATCH``. The last
# is an AWS key ID: its marker holds the words "aws" and "access", so it is the context of
# a secret after it.
_MATCH_STARTS = (
    *("bearer", "api_key", "token=" + "0" * 16),
    *("password=", "passwd", "secret", "pwd", "secret_access_key"),
    *("awssecret", "awsaccess", "AKIA" + "0" * 16),
)
_MISSING_TEXTS = tuple(sorted({text[:n] for text in _MATCH_STARTS for n in range(len(text) + 1)}))
# What a match that starts in the missing text can hide of the text after it: the rest of a
# keyword or of a value, separators, and a value. Known limit: the words around an AWS secret can
# take a match further than this.
_LOST_MATCH = re.compile(r"\s*\S*[\s:=]*\S*")


def redactable_tail(data: bytes, start: int = 0, *, dropped: bool) -> str:
    """The end of ``data``, from ``start`` or later, cut so that redacting it is safe.

    For a caller that keeps only the end of a longer text. A cut inside a credential
    leaves a rest that no pattern matches, so the cut has to be chosen before
    :func:`redact_secrets` runs. The returned text is NOT redacted.

    ``start`` is the first byte the caller wants. Bytes before it are context that the
    caller has and will not show. ``dropped`` says that text before ``data`` is missing,
    so ``data`` itself can start inside a credential.

    With ``start=0`` and ``dropped=False`` nothing is cut, and all of ``data`` is returned.
    With ``dropped=True`` the first line of ``data`` always goes, also with ``start=0``: it
    can be the rest of a longer line.

    The cut is after a line end, so the rest of a cut line is dropped whatever its
    length. A keyword and its value can stand on two lines (``token:`` and then the
    value), so two more things must hold: the tail redacts to the same text alone as it
    does after the context, and no match that starts in the missing text can make the
    tail's first value one to redact. If not, the cut moves on: to the next line, then in
    growing steps, but never over more than half of what is left. So the number of tries
    stays small, and a short text keeps its end. Returns ``""`` when no cut that was tried is safe.
    """
    if start <= 0 and not dropped:
        return data.decode("utf-8", errors="replace")
    whole: Optional[str] = None
    step = 1
    while (line_end := _LINE_END.search(data, max(0, start - 1))) is not None:
        tail = data[line_end.end() :].decode("utf-8", errors="replace")
        # Without the rest of a character that the start of data cut: it may be a blank.
        head = data[: line_end.end()].lstrip(_UTF8_CONTINUATION).decode("utf-8", errors="replace")
        if not (dropped and _may_continue_a_match(head, tail)):
            if whole is None:
                whole = redact_secrets(data.decode("utf-8", errors="replace"))[0]
            if whole.endswith(redact_secrets(tail)[0]):
                return tail
        # Never skip more than half of what is left, so that a short text keeps its end.
        half = (len(data) - line_end.end()) // 2
        start = line_end.end() + max(1, min(step, half))
        step *= 4
    return ""


def _may_continue_a_match(head: str, tail: str) -> bool:
    """Whether text missing before ``head`` could make a match reach into ``tail``.

    There are two ways. A match that starts in the missing text can hide the start of ``head``
    from a line above. Then a keyword inside another value counts too, so ``head`` can end in
    one that redacting ``head`` and ``tail`` alone does not use. Or the missing text ends in
    the keyword part itself. For that, puts every text that a match can have lost in front of
    the real text and redacts it. The real text is not changed, because a pattern can count
    each of its characters.
    """
    head = _strip_invisible(head)
    text = head + _strip_invisible(tail)
    value = _NOT_SEPARATOR.search(text, len(head))
    if value is None:
        return False
    # The line end stands for the one in the missing text.
    below = "\n" + text[: value.start() + 256]
    lost = _LOST_MATCH.match(below)
    hidden = [lost.span()] if lost else []
    cut = 1 + len(head)
    if any(start < cut < end for start, end, _ in _matches_from_later_lines(below, hidden)):
        return True
    if _NOT_SEPARATOR.search(head, _KEYWORD_MAX_CHARS - 1):
        return False  # head shows the whole keyword part, if there is one
    before = _SEPARATORS_AT_END.sub("", head)
    gap = text[len(before) : value.start()]
    if len(gap) > _GAP_MAX_CHARS:
        # Only patterns with no bound can cross this gap. They ask if it holds no ":" or
        # "=", one, or more, and what is next to the value. Keep that, drop the rest.
        far, near = gap[:-_GAP_MAX_CHARS], gap[-_GAP_MAX_CHARS:]
        gap = " ".join(re.findall("[:=]", far)[:2]) + near
    first = text[value.start() : value.start() + 256]  # one value is enough
    alone = redact_secrets(first)[0]
    return any(
        not redact_secrets(f"{missing}{before}{gap}{first}")[0].endswith(alone)
        for missing in _MISSING_TEXTS
    )


def pattern_names() -> Tuple[str, ...]:
    """The ordered names of every credential pattern the gate knows.

    This is the public view of the pattern table: the vault acceptance
    validator refuses an acceptance naming a pattern that is not here, and the
    parametrised redaction tests iterate it so a pattern added to the table is
    covered without anyone remembering to add a test case.
    """
    return tuple(name for name, _pattern in _SECRET_PATTERNS)


def span_sha256(span: str) -> str:
    """Fingerprint of one matched span: lowercase hex SHA-256 of its UTF-8 bytes.

    This is the value an operator writes into a vault note's
    ``cao.secret_ok[].sha256`` to accept one specific finding. It is bound to
    the exact bytes the pattern matched, so editing the credential, or a new
    credential of the same shape appearing in the note, invalidates it.

    Line endings inside the span are normalised to LF first. ``bearer_token``
    and ``secret_assignment`` allow a line break between the key and the
    value, the vault scan hashes the LF-normalised note while the reader hashes
    the file as written, and a CRLF note would otherwise print a fingerprint
    the reader could never match.
    """
    return hashlib.sha256(normalize_line_endings(span).encode("utf-8")).hexdigest()


def normalize_line_endings(text: str) -> str:
    """CRLF and lone CR to LF, leaving every other code point alone.

    This is the one definition of the gate's line-ending rule. ``span_sha256``
    applies it to a matched span and the vault's ``secret_scan_text`` applies it
    to the body it hands the cascade, so the bytes a fingerprint is taken from
    and the bytes a later caller checks against it agree. Unicode line
    separators (U+2028/9) and the vertical tab, form feed and NEL are NOT line
    endings here: the patterns match across them, so rewriting them would
    change what the gate sees.
    """
    return text.replace("\r\n", "\n").replace("\r", "\n")


@dataclass(frozen=True)
class SecretMatch:
    """One pattern match met during a redaction cascade, content-free.

    ``sha256`` is the fingerprint :func:`span_sha256` gives the span as the
    cascade saw it, which is what ``cao memory vault scan --fingerprints``
    prints. ``accepted`` is True when the caller's allowlist named this exact
    ``(pattern, sha256)`` pair. ``passed`` is True when the span actually
    reached the output as the operator fingerprinted it: the pair is accepted
    and so is every match that encloses or overlaps it. ``enclosed_by`` names the nearest match
    that contains this one (``None`` at top level); ``blocked_by`` names the
    match that kept an accepted span out of the output, so a report can tell
    the operator which second fingerprint to accept.
    """

    pattern: str
    sha256: str
    accepted: bool
    passed: bool = False
    enclosed_by: Optional[str] = None
    blocked_by: Optional[str] = None


class _Span:
    """One match, with the text it replaced.

    ``start`` and ``end`` are offsets into the content the cascade started from. ``runs`` are the
    markers in ``text``, each with its offsets there and the ``_Span`` it stands for. Because
    every earlier match is already a marker when a later pattern runs, these are exactly the
    direct children, so the spans of one cascade form a tree.
    """

    __slots__ = (
        "pattern",
        "text",
        "runs",
        "start",
        "end",
        "parent",
        "accepted",
        "passed",
        "blocked_by",
    )

    def __init__(self, pattern: str, text: str, runs: "_Runs", start: int, end: int) -> None:
        self.pattern = pattern
        self.text = text
        self.runs = runs
        self.start = start
        self.end = end
        self.parent: Optional["_Span"] = None
        self.accepted = False
        self.passed = False
        self.blocked_by: Optional[str] = None  # an overlapping span of either search
        for _start, _end, child in runs:
            if child.parent is None:
                child.parent = self

    @property
    def marker(self) -> str:
        return f"[REDACTED:{self.pattern}]"

    @property
    def pair(self) -> Tuple[str, str]:
        return self.pattern, span_sha256(self.text)


# Markers in a text: start, end and what each stands for. A later pattern can match into the
# middle of a marker, so a run can be a part of one.
_Runs = List[Tuple[int, int, _Span]]


def _cascade_step(
    name: str, pattern: Pattern[str], text: str, runs: _Runs
) -> Tuple[str, _Runs, List[_Span]]:
    """One step of the cascade: the new text, its markers, and the matches of this pattern."""
    parts: List[str] = []
    new_runs: _Runs = []
    spans: List[_Span] = []
    todo = runs[::-1]
    last = 0
    shift = 0  # from an offset in the old text to one in the new text
    to_content = 0  # from an offset in the old text to one in the content
    for match in pattern.finditer(text):
        start, end = match.span()
        if end <= start:
            continue
        inside: _Runs = []
        content_start = -1
        while todo and todo[-1][0] < end:
            run_start, run_end, child = todo.pop()
            if run_start < start:
                new_runs.append((run_start + shift, min(run_end, start) + shift, child))
            if run_end > start:
                if run_start <= start:
                    content_start = child.start
                elif content_start < 0:
                    content_start = start + to_content
                inside.append((max(run_start, start) - start, min(run_end, end) - start, child))
            to_content = child.end - run_end
            if run_end > end:
                todo.append((end, run_end, child))
                to_content = child.end - end
                break
        if content_start < 0:
            content_start = start + to_content
        span = _Span(name, match[0], inside, content_start, end + to_content)
        spans.append(span)
        parts += (text[last:start], span.marker)
        new_runs.append((start + shift, start + shift + len(span.marker), span))
        shift += len(span.marker) - (end - start)
        last = end
    if not spans:
        return text, runs, spans
    new_runs += ((start + shift, end + shift, child) for start, end, child in reversed(todo))
    return "".join((*parts, text[last:])), new_runs, spans


class SecretFingerprints:
    """The matches of one redaction cascade, computed once with no allowlist.

    The cascade runs the patterns in order over progressively redacted text,
    so a later pattern can match a span that contains an earlier match's
    marker: ``GITHUB_TOKEN=ghp_...`` is ``github_pat`` on the value and then
    ``bearer_token`` on ``TOKEN=[REDACTED:github_pat]``. The fingerprints are
    taken from this one acceptance-free run, so the values an operator is
    shown are the values the chokepoint checks whatever they go on to accept.
    :meth:`render` then applies an allowlist to the recorded tree without
    re-matching anything. A span is served as fingerprinted only when its own
    pair and the pair of every match enclosing it are accepted; accepting the
    inner ``github_pat`` alone leaves the outer ``bearer_token`` redacted, and
    the report says so.

    ``_added`` holds the spans of the second search (``_matches_from_later_lines``) that hide
    something the cascade shows. Each has its own fingerprint, over the content as it is. A
    text is served only if the cascade serves it AND no span here that is not accepted covers
    it. So what the cascade blocks stays blocked, whatever that search finds.
    """

    __slots__ = ("_content", "_text", "_runs", "_spans", "_added")

    def __init__(self, content: str) -> None:
        self._content = content
        self._text = content
        self._runs: _Runs = []
        self._spans: List[_Span] = []
        for name, pattern in _SECRET_PATTERNS:
            self._text, self._runs, spans = _cascade_step(name, pattern, self._text, self._runs)
            self._spans += spans
        self._added = self._find_added()

    def _find_added(self) -> List[_Span]:
        if not self._spans:
            return []  # see ``redact_secrets``
        content = self._content
        hidden = _merged((span.start, span.end) for _start, _end, span in self._runs)
        # The search reads the content without the invisible characters that are left in it.
        text = _strip_invisible(content)
        visible: Sequence[int] = range(len(content))  # the offset in the content of each character
        ranges = hidden
        stripped: List[_Range] = []
        invisible: List[int] = []
        if len(text) < len(content):
            visible = [i for i, ch in enumerate(content) if not _INVISIBLE.match(ch)]
            ranges = [
                (bisect.bisect_left(visible, i), bisect.bisect_left(visible, j)) for i, j in hidden
            ]
            invisible = [m.start() - i for i, m in enumerate(_INVISIBLE.finditer(content))]
            for _name, pattern in _SECRET_PATTERNS:
                stripped += (match.span() for match in pattern.finditer(text))
        starts = [start for start, _end in hidden]
        added: List[_Span] = []
        for start, end, name in _matches_from_later_lines(text, ranges, stripped, invisible):
            start, end = visible[start], visible[end - 1] + 1
            i = bisect.bisect_right(starts, start) - 1
            if i < 0 or end > hidden[i][1]:
                added.append(_Span(name, content[start:end], [], start, end))
        return added

    def __bool__(self) -> bool:
        return bool(self._spans)

    @property
    def fingerprints(self) -> Tuple[Tuple[str, str], ...]:
        """``(pattern, sha256)`` of every match, in cascade order, then of the added ones."""
        return tuple(span.pair for span in (*self._spans, *self._added))

    def render(self, accepted: Collection[Tuple[str, str]]) -> Tuple[str, Tuple[SecretMatch, ...]]:
        """Apply an allowlist to the recorded cascade.

        Returns the text and one :class:`SecretMatch` per match in the order of
        :attr:`fingerprints`. With an empty allowlist the text is exactly what
        :func:`redact_secrets` produces.
        """
        allow = {(str(name), str(digest)) for name, digest in accepted}
        spans = (*self._spans, *self._added)
        for span in spans:
            span.accepted = bool(allow) and span.pair in allow
            span.passed = False
            span.blocked_by = None
        hidden = list(self._hidden(self._text, self._runs))
        blocking = [span for span in self._added if not span.accepted]
        text = _put_markers(self._content, hidden, blocking)
        # A span that one search serves can still be hidden by the other one, and an added span also
        # by another added one: the two can share a keyword.
        for span in self._added:
            span.passed = span.accepted
        for own, others in (
            (self._spans, blocking),
            (self._added, [span for span, _text in hidden]),
            (self._added, blocking),
        ):
            # ``others`` is sorted by start. ``reach`` holds the last end so far, so that the first
            # one that overlaps is found without a walk over all of them for each span.
            reach = list(itertools.accumulate((other.end for other in others), max))
            for span in own:
                i = bisect.bisect_right(reach, span.start)
                if span.passed and i < len(others) and others[i].start < span.end:
                    span.blocked_by = others[i].pattern
                    span.passed = False
        return text, tuple(self._match(span) for span in spans)

    def redacted(self) -> Tuple[str, List[str]]:
        """The result of :func:`redact_secrets`: the text with an empty allowlist, and the
        patterns that matched, without taking a fingerprint."""
        hidden = [(span, self._text[start:end]) for start, end, span in self._runs]
        fired = {span.pattern for span in (*self._spans, *self._added)}
        return (
            _put_markers(self._content, hidden, self._added),
            sorted(fired, key=_PATTERN_ORDER.__getitem__),
        )

    def _hidden(self, text: str, runs: _Runs) -> Iterator[Tuple[_Span, str]]:
        """What the cascade hides, in order: the match and the text that stands for it."""
        for start, end, span in runs:
            if end - start != len(span.marker) or not span.accepted:
                # Not accepted: the marker stands and every match inside it
                # is absorbed. A partial marker run (a later pattern matched
                # into the middle of a marker) is kept as the literal marker
                # text; that span can never pass, since the operator was
                # shown a fingerprint of marker text, not of its bytes.
                yield span, text[start:end]
            else:
                span.passed = True
                yield from self._hidden(span.text, span.runs)

    @staticmethod
    def _match(span: _Span) -> SecretMatch:
        blocked_by = span.blocked_by
        if span.accepted and not span.passed and blocked_by is None:
            ancestor = span.parent
            while ancestor is not None and ancestor.accepted:
                ancestor = ancestor.parent
            blocked_by = (ancestor or span.parent or span).pattern
        return SecretMatch(
            *span.pair,
            span.accepted,
            span.passed,
            span.parent.pattern if span.parent is not None else None,
            blocked_by,
        )


def _put_markers(content: str, hidden: List[Tuple[_Span, str]], added: List[_Span]) -> str:
    """``content`` with a marker for each hidden part: the union of both kinds of spans.

    An added span and all that overlap it become one marker, with the name of the pattern among
    them that runs last.
    """
    entries = [(span.start, span.end, span.pattern, text) for span, text in hidden]
    entries += ((span.start, span.end, span.pattern, "") for span in added)
    entries.sort(key=lambda entry: entry[0])
    parts: List[str] = []
    last = i = 0
    while i < len(entries):
        first = i
        start, end = entries[i][:2]
        while i < len(entries) and entries[i][0] < end:
            end = max(end, entries[i][1])
            i += 1
        group = entries[first:i]
        parts.append(content[last:start])
        if all(text for *_, text in group):
            parts += (text for *_, text in group)
        else:
            name = max((entry[2] for entry in group), key=_PATTERN_ORDER.__getitem__)
            parts.append(f"[REDACTED:{name}]")
        last = end
    return "".join((*parts, content[last:]))


def fingerprint_secrets(content: str) -> SecretFingerprints:
    """Run the redaction cascade once and keep its matches for :meth:`render`.

    Invisible characters inside a credential are removed first, exactly as
    :func:`redact_secrets` does, so the fingerprints are of the joined token.
    The vault reader uses this two-step form so that a note's acceptances are
    parsed only when the body has a match to apply them to.
    """
    if content and _has_invisible(content):
        content = _strip_invisible_inside_matches(content)
    return SecretFingerprints(content)


def redact_secrets_with_acceptances(
    content: str, accepted: Collection[Tuple[str, str]]
) -> Tuple[str, Tuple[SecretMatch, ...]]:
    """:func:`redact_secrets` with a per-finding allowlist.

    ``accepted`` holds ``(pattern_name, sha256)`` pairs as printed by
    ``cao memory vault scan --fingerprints``, which are the pairs of
    :attr:`SecretFingerprints.fingerprints`. A match whose pair is present,
    and whose enclosing matches are all accepted too, is kept as
    fingerprinted and reported ``passed=True``; every other match is replaced
    by ``[REDACTED:<name>]`` exactly as :func:`redact_secrets` does. With an
    empty allowlist the text is identical to ``redact_secrets(content)[0]``;
    a test asserts this over the pattern table and over nested shapes.

    The allowlist is deliberately pair-shaped. A pattern-only or boolean
    acceptance would silently pass every future credential of that shape in
    the note, so neither exists here: a caller that wants to accept a finding
    must know the bytes it is accepting.

    Fingerprints are independent of the allowlist: they come from one
    acceptance-free cascade (:func:`fingerprint_secrets`), and the allowlist is
    applied to that recorded result rather than by re-running patterns over
    partly unredacted text. That is what keeps the shown and the checked
    fingerprints equal for a credential that two patterns match, such as
    ``NAME_TOKEN=value``.
    """
    if not content:
        return content, ()
    return fingerprint_secrets(content).render(accepted)


def redact_json_leaves(node: Any) -> Any:
    """Recursively :func:`redact_secrets` every string inside a parsed JSON document.

    Dict KEYS are redacted alongside values. A credential is as capable of landing in
    a key as in a value, and no unredacted credential may be persisted; the accepted
    cost is that two keys differing only inside a redacted span collapse into one,
    which loses a member but cannot produce an invalid document. Non-string scalars
    pass through untouched — there is nothing in an ``int`` for a pattern to match.

    PROMOTED HERE from ``script_runner._redact_json_leaves`` by issue #583 Bolt 2, unit
    ``manifest-envelope``, so that BOTH the step-output path and the execution-manifest
    envelope share ONE definition. Two copies of this function would drift, and the
    drift would be silent and security-relevant in the worst direction: one path would
    keep persisting a credential class the other had already learned to catch.

    THIS MODULE IS THE RIGHT HOME because it is a LEAF — it imports only ``re`` and
    ``typing``. ``services/execution_manifest.py`` can therefore depend on it and remain
    a leaf itself, which importing from ``script_runner`` (a heavyweight module) would
    have prevented by inverting the layering that ``step_result.py`` and
    ``step_fingerprint.py`` established.

    OPERATE ON THE PARSED TREE, NEVER ON THE SERIALISED STRING. Redacting a JSON string
    would replace text inside string literals and could span a quote or an escape
    sequence, producing an unparseable document — written successfully and failing on
    every read. Walking parsed values and re-serialising afterwards makes output
    validity hold by construction.

    The structure is context. Scanning a key and its value separately loses what the
    text pattern needs for an AWS secret access key, so a 40-character value under a
    ``SecretAccessKey``-style key, or the ``value`` of a ``{name, value}`` entry whose
    name is one, is redacted whole as ``aws_secret_access_key`` (see
    ``_keyed_secret_name``). A bare 40-character run under any other key is still left
    alone, as in text.
    """
    if isinstance(node, str):
        redacted, _fired = redact_secrets(node)
        return redacted
    if isinstance(node, dict):
        entry_hit = _entry_secret_name(node)
        out: Dict[Any, Any] = {}
        for key, value in node.items():
            hit = _keyed_secret_name(key, value)
            if hit is None and entry_hit is not None and key in _ENTRY_VALUE_KEYS:
                hit = entry_hit
            out[redact_json_leaves(key)] = f"[REDACTED:{hit}]" if hit else redact_json_leaves(value)
        return out
    if isinstance(node, list):
        return [redact_json_leaves(v) for v in node]
    return node
