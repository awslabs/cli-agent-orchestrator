"""What ``redact_secrets`` hides must not depend on where the text starts.

A value can end in a keyword: in a list of names such as ``prod/db/api_token``, each name is
the value of the one before. Two rules are tested here:

* What the cascade of patterns hides stays hidden, and a text that it blocks in the vault stays
  blocked. The cascade is written down again in this file, so a change to it is seen.
* What is hidden when the text starts at a line is hidden in any longer text too.
"""

import itertools
import random
import re
import string

import pytest

from cli_agent_orchestrator.services import secret_gate
from cli_agent_orchestrator.services.secret_gate import (
    _SECRET_PATTERNS,
    _cascade_step,
    _merged,
    _overlapping_matches,
    _strip_invisible,
    _strip_invisible_inside_matches,
    find_secret_matches,
    fingerprint_secrets,
    redact_secrets,
    redact_secrets_with_acceptances,
    scan_for_secrets,
    span_sha256,
)

ALPHABET = string.ascii_letters + string.digits
# Built at run time, so that no literal here reads as a credential.
VALUE = "".join(ALPHABET[(i * 7) % 62] for i in range(32))
AWS_VALUE = "aZ" + "".join(ALPHABET[(i * 11) % 62] for i in range(38))
JWT_REST = ".ey" + "J" + "b3" * 10 + "." + "c4" * 10
KEY_ID = "AK" + "IA" + "Q7" * 8
PEM_HEADER = "-----BEGIN " + "PRIVATE KEY-----"
LINE_ENDS = pytest.mark.parametrize("line_end", ["\n", "\r\n", "\r"], ids=["LF", "CRLF", "CR"])


def names(word: str, count: int, line_end: str = "\n") -> str:
    return "".join(f"prod/payments-svc-{i:03}/{word}{line_end}" for i in range(count))


class TestNamesBeforeAValue:
    @LINE_ENDS
    @pytest.mark.parametrize(
        "word", ["api_token", "api_key", "api-key", "apikey", "bearer", "API_TOKEN"]
    )
    def test_a_value_after_any_number_of_names_is_redacted(self, word, line_end):
        shown = [
            count
            for count in range(9)
            if VALUE in redact_secrets(f"{names(word, count, line_end)}{VALUE}{line_end}done")[0]
        ]
        assert shown == [0]  # without a name there is no keyword

    @LINE_ENDS
    def test_a_chain_becomes_one_marker_and_the_text_around_it_stays(self, line_end):
        text = f"start{line_end}{names('api_token', 4, line_end)}{VALUE}{line_end}done"
        assert redact_secrets(text) == (
            f"start{line_end}prod/payments-svc-000/api_[REDACTED:bearer_token]{line_end}done",
            ["bearer_token"],
        )

    @pytest.mark.parametrize("before", [":", "=", " = "])
    def test_a_separator_can_stand_on_either_line(self, before):
        chain = f"prod/payments/api_token{before}\n" * 2
        assert VALUE not in redact_secrets(f"{chain}{VALUE}\n")[0]
        chain = f"prod/payments/api_token\n{before}" * 2
        assert VALUE not in redact_secrets(f"{chain}{VALUE}\n")[0]

    @pytest.mark.parametrize("hidden", ["\u200b", "\u00ad", "\ufeff"], ids=ascii)
    @pytest.mark.parametrize("count", range(1, 9))
    def test_an_invisible_character_in_the_separator_changes_nothing(self, count, hidden):
        """On main this fails for an even number of names."""
        chain = names("api_token", count + count % 2)
        text = f"{chain[:-1]}{hidden}\n{VALUE}\n"
        assert VALUE not in redact_secrets(text)[0]

    def test_an_aws_secret_that_ends_in_a_context_for_the_next_one(self):
        first = AWS_VALUE[:-9] + "awssecret"
        text = f"aws secret\n{first}\n{AWS_VALUE}\n"
        assert redact_secrets(text) == (
            "[REDACTED:aws_secret_access_key]\n",
            ["aws_secret_access_key"],
        )

    @pytest.mark.parametrize("between", ["=", " id = "])
    def test_an_aws_context_between_the_first_context_and_its_value(self, between):
        """The match that starts at the second "aws" reaches further than the first one.

        With the longer text both gaps of the pattern have their full length.
        """
        first = "aZ" + "b" * 12 + "secret" + "c" * 20
        line = f"aws{between}{first}\n{AWS_VALUE}\n"
        assert AWS_VALUE not in redact_secrets(line)[0]
        assert AWS_VALUE not in redact_secrets(f"aws secret\r{line}")[0]

    def test_a_text_in_which_no_match_goes_over_a_line_end_is_not_changed(self):
        """There the lines before make no difference, so the result is that of the cascade."""
        one_line = f"api_key: {VALUE}token {VALUE[::-1]} aws_secret: '{AWS_VALUE}', next\n"
        for text in (one_line, one_line * 3):
            assert redact_secrets(text) == cascade(text)[:2]
        # Next to a match that does, the other lines are not changed either.
        assert redact_secrets(f"{one_line}token\n{VALUE}\n{one_line}")[0] == (
            f"{cascade(one_line)[0]}[REDACTED:bearer_token]\n{cascade(one_line)[0]}"
        )


class TestAcrossPatterns:
    """A match of one pattern must not use up what a later pattern needs."""

    def test_the_keyword_of_a_password_ends_the_value_of_a_token(self):
        text = "api_token\nprod/payments/db_password: hunter2hunter2\ndone"
        assert redact_secrets(text) == (
            "api_[REDACTED:secret_assignment]\ndone",
            ["bearer_token", "secret_assignment"],
        )

    @pytest.mark.parametrize("separator", [":\n", "= ", ": ", " =\n"])
    def test_with_the_separator_in_either_match(self, separator):
        text = f"api_token\nprod/payments/db_password{separator}hunter2x\n"
        assert "hunter2x" not in redact_secrets(text)[0]

    def test_a_keyword_ends_an_aws_secret(self):
        for keyword, value in (("token", VALUE), ("password:", "hunter2x")):
            secret = AWS_VALUE[: 40 - len(keyword.rstrip(":"))] + keyword
            assert value not in redact_secrets(f"aws secret\n{secret}\n{value}\n")[0]

    def test_a_keyword_in_the_gap_of_an_aws_secret(self):
        """The gap can hold a CR. The text after the header is only hidden as a token."""
        rest = "MIIEvQ" + "x7" * 10
        for keyword in ("api_key ", "api_key\r"):
            line = f"{keyword}{AWS_VALUE}={PEM_HEADER}{rest}\r"
            assert rest not in redact_secrets(line)[0]
            assert rest not in redact_secrets(f"aws secret\r{line}")[0]
        # On one line there is nothing to add: the text after the secret stays.
        text = f'aws_secret: "{AWS_VALUE}", next'
        assert redact_secrets(text)[0] == '[REDACTED:aws_secret_access_key]", next'

    def test_a_blank_that_a_marker_hides_does_not_end_a_value(self):
        """The AWS match has a blank, and the marker in its place has none.

        The pair below it is for a chain, which main does not hide at all.
        """
        text = f"api_key\n{KEY_ID}\raws access x {AWS_VALUE}'{VALUE}\n"
        assert VALUE not in redact_secrets(text)[0]
        assert VALUE not in redact_secrets(names("api_token", 2) + VALUE + "\n" + text)[0]

    @pytest.mark.parametrize("line_end", ["\r", "\r\n"], ids=["CR", "CRLF"])
    def test_a_token_ends_after_the_separator_of_a_password_in_an_aws_match(self, line_end):
        line = f"{AWS_VALUE[:32]}password: hunter2x\n"
        text = f"api_key\nprod/payments/aws_secret aws{line_end}{line}"
        assert "hunter2x" not in redact_secrets(line)[0]
        assert "hunter2x" not in redact_secrets(text)[0]

    def test_a_match_that_starts_after_a_marker_keeps_its_own_end(self):
        """A match of a third pattern stands between the two keywords."""
        pat = "gh" + "p_" + "a1" * 18 + "token"
        text = f"token: {pat}\nprod/payments/pwd=\nhunter2x=\n"
        assert "hunter2x" not in redact_secrets(text[text.index("prod") :])[0]
        assert "hunter2x" not in redact_secrets(text)[0]

    def test_a_key_id_marker_is_a_context_up_to_its_full_gap(self):
        """The marker of a key ID is a context for an AWS secret, up to a number of characters."""
        key_id = KEY_ID[:-5] + "TOKEN"
        for gap in (1, 15):
            text = f"{key_id}{'.' * (gap - 1)}={AWS_VALUE}\n"
            assert AWS_VALUE not in redact_secrets(text)[0], gap

    def test_a_token_that_an_aws_secret_cuts_is_found_as_a_whole(self):
        header = "ey" + "J" + "a1B" * 12 + "c"
        line = f"api_key=\n{header}{JWT_REST}={VALUE}\n"
        assert VALUE not in redact_secrets(line)[0]
        for before in (KEY_ID + "\r", "aws secret\r"):
            assert VALUE not in redact_secrets(before + line)[0], before

    def test_an_aws_secret_is_the_first_part_of_a_token_of_another_kind(self):
        header = "ey" + "J" + "a1B" * 12 + "c"
        assert len(header) == 40
        result, fired = redact_secrets(f"aws secret\n{header}{JWT_REST}\n")
        assert result == "[REDACTED:jwt]\n"
        assert fired == ["aws_secret_access_key", "jwt"]

    def test_text_joined_to_a_marker_stays_hidden_after_a_chain(self):
        """The header has a blank, so only its marker makes the rest part of the value."""
        rest = "MIIEvQ" + "x7" * 10
        line = f"prod/payments/db_password: {PEM_HEADER}{rest}\n"
        for count in range(4):
            assert rest not in redact_secrets(names("api_token", count) + line)[0], count

    def test_each_match_is_put_in_its_own_place(self):
        """More than one chain, with matches of other patterns around them."""
        secret = AWS_VALUE[:35] + "token"
        pat = "gh" + "p_" + "a1" * 18
        block = f"aws secret\n{secret}\n{VALUE}\n{pat} ok\n"
        result = redact_secrets(f"{pat} first\n{block * 3}")[0]
        one = "[REDACTED:bearer_token]\n[REDACTED:github_pat] ok\n"
        assert result == "[REDACTED:github_pat] first\n" + one * 3

    def test_a_key_id_is_the_context_of_an_aws_secret(self):
        """Its marker is. The value before it uses it up as a part of its own context."""
        line = f"{KEY_ID} token {AWS_VALUE}\n"
        assert AWS_VALUE not in redact_secrets(line)[0]
        for before in ("api_key\n", f"api_key\n{VALUE[:12]}/api_key\n", "aws secret\r"):
            assert AWS_VALUE not in redact_secrets(before + line)[0], before

    @pytest.mark.parametrize("word", ["password", "passwd", "secret", "pwd", "PWD"])
    @pytest.mark.parametrize("separator", ["= ", ":\n"])
    def test_each_password_word_can_end_a_token(self, word, separator):
        text = f"token\nprod/payments/auth_{word}{separator}hunter2x\n"
        assert "hunter2x" not in redact_secrets(text)[0]

    @pytest.mark.parametrize("word", ["bearer", "api_key", "api-key", "apikey", "token", "TOKEN"])
    @pytest.mark.parametrize("separator", ["", ":", "=:", "==="])
    def test_each_token_word_can_end_a_value(self, word, separator):
        """Its separator can begin in the match and go on after it."""
        text = f"apikey\n{VALUE}{word}{separator}\n{VALUE[::-1]}\n"
        assert VALUE[::-1] not in redact_secrets(text)[0]

    def test_a_match_that_starts_before_a_line_and_goes_over_it(self):
        """The marker of the AWS secret has no line end, so the first keyword reaches the end."""
        secret = "aZ" + "b1" * 19
        line = f"{secret}zz{'pass'}wd=hunter2x"
        text = f"awssecret:\r{line}\n"
        assert "hunter2x" not in redact_secrets(line)[0]
        assert "hunter2x" not in redact_secrets(text)[0]


M_AWS, M_KEY_ID, M_TOKEN, M_PASSWORD, M_GITLAB, M_PEM = (
    f"[REDACTED:{name}]"
    for name in (
        "aws_secret_access_key",
        "aws_access_key",
        "bearer_token",
        "secret_assignment",
        "gitlab_pat",
        "pem_private_key",
    )
)
PWD = "pass" + "word"


@pytest.mark.parametrize(
    "text, expected",
    [
        # A key ID is a context, also when another value uses up the keyword before it.
        (f"api_key\nprod/x_{PWD}: {KEY_ID} {AWS_VALUE}_{VALUE}", M_PASSWORD),
        # The blanks that the separator of a keyword inside an AWS match needs, in any case.
        (f"aws\rsecret ={AWS_VALUE}-{VALUE}", M_PASSWORD),
        (f"aws\rsecret  ={AWS_VALUE}-{VALUE}", M_PASSWORD),
        (f"AWSSECRET\rTOKEN {AWS_VALUE}.{VALUE}", M_TOKEN),
        (f"{PWD}:\nPASSWD=\nhunter2x", M_PASSWORD),
        # Invisible characters outside a value stay where they are.
        ("\u00ad" * 12 + f"api_key\n{VALUE}", "\u00ad" * 12 + M_TOKEN),
        # The second keyword is on the same line as the first, so this is as in the cascade.
        (f"pwd=passwd=\r{VALUE}\u200b", f"{M_PASSWORD}\r{VALUE}\u200b"),
        # A long match and a shorter one inside it, both over a line end.
        (f"api_key\nawsaccess\n{AWS_VALUE}[\ufe0f{PWD} =hunter2x", M_PASSWORD),
        # An invisible character before a match is not inside it.
        (
            f"\ufeff{'sk'}-ant-{VALUE[:17]}token {VALUE[:16]}",
            f"\ufeff[REDACTED:anthropic_api_key] {VALUE[:16]}",
        ),
        ("\u200d\u034fpwd:secret= hunter2", f"\u200d\u034f{M_PASSWORD} hunter2"),
        # The place of an invisible character is counted without the ones before it.
        (
            "\u00ad" * 60 + f"{'sk'}-admin-{VALUE[:20]}api_key\n{VALUE[:12]}bearer\u200d\n{VALUE}",
            "\u00ad" * 60 + f"[REDACTED:openai_api_key]\n{VALUE[:12]}{M_TOKEN}",
        ),
        # All on one line: as in the cascade, also with an invisible character in the value.
        (
            f"api_key {VALUE}token {VALUE[:12]}\u200b{VALUE}",
            f"{M_TOKEN} {VALUE[:12]}\u200b{VALUE}",
        ),
        # The same after a chain on other lines.
        (
            f"token\n{VALUE}\napi_key {VALUE}token {VALUE[:12]}\u200b{VALUE}",
            f"{M_TOKEN}\n{M_TOKEN} {VALUE[:12]}\u200b{VALUE}",
        ),
        # An invisible character on another line, or right after the match, changes nothing.
        (
            f"bearer=\u200e{VALUE[:8]}secret:\napi_key {VALUE[:9]}api_key:\n{VALUE[:16]}",
            f"{M_TOKEN}\n{M_TOKEN}\n{VALUE[:16]}",
        ),
        (
            f"bearer=\u200e{VALUE[:9]}{PWD}:\napi_key {VALUE[:9]}api_key::\u200e\n{VALUE[:16]}",
            f"{M_TOKEN}\n{M_TOKEN}\n{VALUE[:16]}",
        ),
        (f"secretaccesskey:\n{AWS_VALUE}\u2060", f"{M_AWS}\u2060"),
        # The value on the third line has one inside its keyword.
        (
            f"\u2060bearer:{VALUE[:9]}{PWD}:\nbearer::={VALUE[:10]}api_key\r{VALUE[:10]}api_ke\u202ey",
            f"\u2060{M_TOKEN}\n{M_TOKEN}",
        ),
        # Also the same line, and the character after the value changes nothing.
        (f"api_key:{VALUE}{PWD}:\nhunter2x\u202e", f"{M_TOKEN}\nhunter2x\u202e"),
        # Spans that only touch stay two.
        (
            f"{'gl'}pat-{VALUE[:20]}_awspwd=secret\n{AWS_VALUE},",
            f"{M_GITLAB}{M_PASSWORD}",
        ),
        (f"aws\rSecret={AWS_VALUE}{KEY_ID}", f"{M_AWS}{M_KEY_ID}"),
    ],
)
def test_the_exact_text(text, expected):
    assert redact_secrets(text)[0] == expected


# A path of 40 characters that is a context for a second AWS secret, in the place of a first one.
CONTEXT_PATH = "prod/payments/deploy/region/aws" + "Access" + "Key"
TOKEN_WORDS = ("bearer", "api_key", "api-key", "apikey", "token")
PASSWORD_WORDS = ("password", "passwd", "secret", "pwd")


class TestAKeywordBetweenTwoValues:
    """A second AWS match can start inside the value of the first, with a keyword between."""

    @pytest.mark.parametrize("joined", ["-", ".", "_", "="])
    @pytest.mark.parametrize("keyword", [f"{w}=" for w in (*TOKEN_WORDS, *PASSWORD_WORDS)])
    def test_the_text_after_the_second_value_is_part_of_the_value(self, keyword, joined):
        text = f"aws secret id: {CONTEXT_PATH} {keyword}{AWS_VALUE}{joined}{VALUE}\n"
        assert len(CONTEXT_PATH) == 40
        assert VALUE not in redact_secrets(text)[0]

    @pytest.mark.parametrize("separator", [" ", "\n", " : ", "= ", " =\n", "  = "])
    @pytest.mark.parametrize("word", [*TOKEN_WORDS, *PASSWORD_WORDS, "TOKEN", "PASSWD"])
    def test_a_blank_in_the_separator_stays_a_separator(self, word, separator):
        if word.lower() in PASSWORD_WORDS and not separator.strip():
            separator = f":{separator}"
        text = f"aws secret id: {CONTEXT_PATH} {word}{separator}{AWS_VALUE}-{VALUE}\n"
        assert VALUE not in redact_secrets(text)[0]

    def test_a_value_goes_on_over_a_blank_that_a_marker_hides(self):
        """The third value has its context in the second one, on the line before."""
        second = "aZ" + "b" * 21 + "awssecret" + "c" * 8
        text = f"aws secret id: {CONTEXT_PATH}: bearer {second}.\n{AWS_VALUE}-{VALUE}\n"
        assert VALUE not in redact_secrets(text)[0]

    @pytest.mark.parametrize("keyword", ["token=", "password="])
    def test_an_accepted_token_stays_blocked_by_the_match_around_it(self, keyword):
        """The vault must not serve a token raw because the match around it was lost."""
        pat = "gh" + "p_" + "a1" * 18
        text = f"aws secret id: {CONTEXT_PATH} {keyword}{AWS_VALUE}-{pat}\n"
        pairs = fingerprint_secrets(text).fingerprints
        accepted = [pair for pair in pairs if pair[0] == "github_pat"]
        assert len(accepted) == 1
        result, matches = redact_secrets_with_acceptances(text, accepted)
        assert pat not in result
        assert not any(match.passed for match in matches)
        # Only with the pair of every match is the text served.
        for missing in pairs:
            allowed = [pair for pair in pairs if pair != missing]
            result = redact_secrets_with_acceptances(text, allowed)[0]
            assert pat not in result or missing[0] == "aws_secret_access_key"
        assert redact_secrets_with_acceptances(text, pairs)[0] == text


class TestInvisibleCharactersAroundAnAwsSecret:
    """The AWS pattern looks at the character after the secret, so a removed one can end it."""

    TAIL = "Tail" * 6
    INVISIBLE = pytest.mark.parametrize("hidden", ["\u200b", "\u00ad", "\ufeff"], ids=ascii)

    @INVISIBLE
    @pytest.mark.parametrize(
        "before",
        ["awsSecret=", "aws access token ", "awssecretoken\n", f"{KEY_ID}token "],
        ids=["name", "gap", "line-before", "key-id"],
    )
    def test_a_longer_value_stays_hidden(self, before, hidden):
        """It is no AWS secret, because it goes on, but it is the value of the keyword."""
        text = f"{before}{AWS_VALUE}{hidden}{self.TAIL}\n"
        assert self.TAIL not in redact_secrets(text)[0]

    @INVISIBLE
    def test_an_accepted_key_after_it_stays_blocked(self, hidden):
        key = "sk-" + "proj-" + "k3Y" * 10
        text = f"aws secret token={AWS_VALUE}{hidden}{key}\n"
        pairs = [
            pair for pair in fingerprint_secrets(text).fingerprints if pair[0] == "openai_api_key"
        ]
        assert len(pairs) == 1
        assert key not in redact_secrets_with_acceptances(text, pairs)[0]

    def test_a_token_that_ends_in_the_context_stays_hidden(self):
        """Without the first invisible character the gap of the AWS pattern is short enough.

        The match for the secret would then start inside the token before it.
        """
        body = f"{VALUE}Q" + "aws"
        text = f"{'gh'}p_{body} pwd=abcpwd =\u200bxxxxxxxaccess {AWS_VALUE}\u200btail\n"
        assert body[:8] in text
        assert body[:8] not in redact_secrets(text)[0]

    def test_a_removed_character_is_not_what_separates_two_lines(self):
        """The step that removes these characters has matches that go over a line end too.

        The token uses the first keyword up, so in the cascade no match does.
        """
        line = f"prod/payments/x_{'pass'}word:\u200b\n{VALUE}\n"
        text = f"{'gl'}pat-{VALUE[:20]}{'pass'}word:\u200b\n{line}"
        assert VALUE not in redact_secrets(line.replace("\u200b", ""))[0]
        assert VALUE not in redact_secrets(text)[0]


@pytest.mark.parametrize(
    "before, after",
    [
        ("", "\nok\nwo\u200brd"),
        ("wo\u200brd ", ""),
        ("", "\u00ad"),
        ("\ufeffok\n", "\nwo\u2060rd"),
        (f"{PWD}=\nwoxxxxx\u200brd ", "\nok"),
    ],
)
def test_an_invisible_character_elsewhere_changes_nothing(before, after):
    """The token uses the keyword up, and no rule asks to redact the word on the next line."""
    word = VALUE[:17]
    token = f"{'gh'}p_{VALUE}{VALUE[:4]}BEARER"
    assert word in redact_secrets(f"{token}\n{word}\n")[0]
    assert word in redact_secrets(f"{before}{token}\n{word}{after}\n")[0]


def test_a_value_long_enough_only_by_an_invisible_character_is_a_known_limit():
    """It counts for the shortest length, unless a match before it removes it. As in the cascade.

    If this fails because the value is now hidden, remove the limit from the docs.
    """
    line = f"{AWS_VALUE[:35]}token=\u00ad{VALUE[:15]}\n"
    assert VALUE[:15] not in redact_secrets(line)[0]
    text = f"aws_access_key\n{line}"
    assert VALUE[:15] in redact_secrets(text)[0]
    assert VALUE[:15] in cascade(text)[0]


def test_an_invisible_character_in_the_value_before_is_a_known_limit():
    """It makes the first value long enough to use up the second keyword. As in the cascade."""
    text = f"prod/x_api_key: {VALUE[:5]}\u200b{VALUE[5:7]}api_key:\n{VALUE}\n"
    assert VALUE in redact_secrets(text)[0]
    assert VALUE in cascade(text)[0]


def cascade(text, accepted=()):
    """The cascade alone: the text, the patterns, what is shown, and the fingerprints.

    Written down as it was before the second search. What is shown is a set of offsets into the
    text without the invisible characters that are removed.
    """
    content = _strip_invisible_inside_matches(text)
    now, origin = content, list(range(len(content)))
    fired, pairs = [], []
    for name, pattern in _SECRET_PATTERNS:
        parts, new_origin, last = [], [], 0
        for match in pattern.finditer(now):
            start, end = match.span()
            pairs.append((name, span_sha256(match[0])))
            marker = f"[REDACTED:{name}]"
            inside = (len(marker), pairs[-1] in accepted, match[0], origin[start:end])
            parts += (now[last:start], marker)
            new_origin += origin[last:start] + [inside] * len(marker)
            last = end
        if last:
            fired.append(name)
            now, origin = "".join(parts) + now[last:], new_origin + origin[last:]
    return now, fired, set(_served(origin)), pairs


def _served(origin):
    """The offsets in ``origin``, also those in a match that is accepted and stands there whole."""
    i = 0
    while i < len(origin):
        if isinstance(origin[i], int):
            yield origin[i]
            i += 1
            continue
        end = i
        while end < len(origin) and origin[end] is origin[i]:
            end += 1
        length, is_accepted, _text, inside = origin[i]
        if is_accepted and end - i == length:
            yield from _served(inside)
        i = end


def served(text, accepted=()):
    """What the code under test shows, as offsets like those of ``cascade``.

    The content is swapped for one of unique characters, so each can be told in the result.
    """
    found = fingerprint_secrets(text)
    result, _matches = found.render(accepted)
    content = found._content
    found._content = "".join(chr(0xF0000 + i) for i in range(len(content)))
    marked = found.render(accepted)[0]
    offsets = {ord(c) - 0xF0000 for c in marked if ord(c) >= 0xF0000}
    assert "".join(content[ord(c) - 0xF0000] if ord(c) >= 0xF0000 else c for c in marked) == result
    return offsets


def random_text(rng: random.Random, invisible: bool = True) -> str:
    """Names, values, tokens and separators in a random order."""

    def run(length: int) -> str:
        return "".join(rng.choices(ALPHABET, k=length))

    keywords = (*TOKEN_WORDS, *PASSWORD_WORDS, "aws_secret", "awsaccess")
    parts: list[str] = []
    for _ in range(rng.randrange(3, 10)):
        kind = rng.randrange(10)
        if kind < 4:
            parts.append(f"prod/{run(rng.choice((3, 12)))}/{rng.choice(keywords)}")
        elif kind == 4:
            tokens = (
                PEM_HEADER + run(20),
                KEY_ID[:-3] + "PWD",
                "gh" + "p_" + run(36) + rng.choice(("aws", "token", "")),
                "gl" + "pat-" + run(17) + rng.choice(("aws", "pwd", "secret")),
                "ey" + "J" + run(37) + JWT_REST,
            )
            parts.append(rng.choice(tokens))
        elif kind == 5:
            parts.append(f"aZ{run(33)}{rng.choice(('token', run(5)))}")
        elif kind == 6:
            context = f"aZ{run(rng.choice((4, 14)))}aws{rng.choice(('Access', 'secret'))}{run(40)}"
            gap = f"{rng.choice(' :.')}{rng.choice(keywords)}{rng.choice('= ')}"
            parts.append(f"aws secret {context[:40]}{gap}aZ{run(38)}-{run(12)}")
        elif kind == 7:
            gap = f"{rng.choice(keywords)}{rng.choice(' =' + chr(10) + chr(13))}"
            parts.append(f"aws secret {gap}aZ{run(38)}{rng.choice(('', '-'))}{run(12)}")
        else:
            parts.append(run(rng.choice((8, 16, 32))))
        parts.append(rng.choice(("\n", "\n", "\r\n", "\r", " ", ": ", "=", ":\n", " = \n")))
    text = "".join(parts)
    while invisible and rng.random() < 0.6:
        at = rng.randrange(len(text) + 1)
        text = text[:at] + rng.choice("\u200b\u00ad\ufeff") + text[at:]
    return text


def test_what_the_cascade_hides_stays_hidden():
    """The first rule. It holds whatever the second search finds, so no shape is left out."""
    rng = random.Random(20261230)
    added = 0
    for _ in range(1_500):
        text = random_text(rng)
        _result, fired, cascade_shows, pairs = cascade(text)
        shown = served(text)
        assert shown <= cascade_shows, ascii(text)
        added += shown != cascade_shows
        result, kinds = redact_secrets(text)
        found = fingerprint_secrets(text)
        assert found.render(())[0] == result, ascii(text)
        # The patterns are those of the cascade and those of the added spans, in order.
        assert set(kinds) == {*fired, *(pair[0] for pair in found.fingerprints)}
        assert [name for name in dict(_SECRET_PATTERNS) if name in kinds] == kinds
        # The fingerprints of the cascade stay as they are, and come first.
        assert list(found.fingerprints[: len(pairs)]) == pairs, ascii(text)
        if shown == cascade_shows:
            assert (result, kinds) == (_result, fired)
            assert len(found.fingerprints) == len(pairs)
    assert added > 300, "the texts must hold values that only the second search finds"


def test_what_the_cascade_blocks_in_the_vault_stays_blocked():
    """The same for acceptances: a text is served only if both searches serve it."""
    rng = random.Random(20261231)
    kept_back = 0
    for _ in range(1_000):
        text = random_text(rng)
        everything = fingerprint_secrets(text).fingerprints
        old = set(cascade(text)[3])
        for _ in range(3):
            accepted = {pair for pair in everything if rng.random() < 0.7}
            shown = served(text, accepted)
            cascade_serves = cascade(text, accepted)[2]
            assert shown <= cascade_serves, ascii((text, accepted))
            kept_back += shown != cascade_serves
        # With the old pairs alone, an added span that has no old pair is not served.
        found = fingerprint_secrets(text)
        shown = served(text, old)
        for span in found._added:
            if span.pair not in old:
                assert shown.isdisjoint(range(span.start, span.end)), ascii(text)
        assert served(text, everything) == cascade(text, everything)[2], ascii(text)
    assert kept_back > 100, "the texts must hold added spans that are not accepted"


@pytest.mark.parametrize("invisible", [False, True], ids=["plain", "invisible"])
def test_no_character_depends_on_the_lines_before_it(invisible):
    """The second rule, for every line start and every character."""
    rng = random.Random(20270101)
    hidden = 0
    for _ in range(1_500):
        text = random_text(rng, invisible)
        shown = _visible(text, served(text))
        for line_end in re.finditer(r"\r\n|\r|\n", text):
            line = text[line_end.end() :]
            rest = _strip_invisible(line)
            before = len(_strip_invisible(text)) - len(rest)
            # A character that is hidden only if the invisible ones count is the known limit above.
            alone = {before + offset for offset in _visible(line, served(line)) | served(rest)}
            hidden += len(rest) - len(alone)
            assert {offset for offset in shown if offset >= before} <= alone, ascii((text, line))
    assert hidden > 100_000, "the texts must hold values that are redacted"


def test_where_the_cascade_finds_nothing_there_is_nothing_to_add():
    """Such a text is returned without the second search. Without this it could show a value."""
    rng = random.Random(20270102)
    # Many of these are one character short of a match, or split by an invisible character.
    pieces = (
        *("aws", "secret", "access", "SecretAccessKey", "token", "api_key", "bearer", PWD, "pwd="),
        *(KEY_ID, KEY_ID[:-1], AWS_VALUE, AWS_VALUE[:39], VALUE[:16], VALUE[:15], "hunter2"),
        *("gh" + "p_" + "a1" * 18, PEM_HEADER, "sk-" + "ant-", "ey" + "J" + "a1" * 5, JWT_REST),
        *(" ", "\n", "\r", "=", ":", "'", "-", ".", "x"),
    )
    invisible = "\u200b\u00ad\ufeff\ufe0f\u180e"
    nothing = 0
    for _ in range(20_000):
        text = "".join(rng.choices(pieces, k=rng.randrange(1, 6)))
        for _ in range(rng.randrange(1, 4)):
            at = rng.randrange(len(text) + 1)
            text = text[:at] + rng.choice(invisible) + text[at:]
        fired = redact_secrets(text)[1]
        if not fired:
            nothing += 1
            assert scan_for_secrets(text) is None, ascii(text)
            assert redact_secrets(text) == (text, [])
            assert not fingerprint_secrets(text).fingerprints
    assert 5_000 < nothing < 18_000, "the texts must include both answers"


def test_ordinary_text_with_an_emoji_does_not_pay_for_the_second_search(monkeypatch):
    def search(*_args):
        raise AssertionError("the second search ran")

    monkeypatch.setattr(secret_gate, "_matches_from_later_lines", search)
    text = "All checks passed \u2705\ufe0f\nnext line\n" * 3
    assert redact_secrets(text) == (text, [])
    assert fingerprint_secrets(text).render(()) == (text, ())
    with pytest.raises(AssertionError, match="second search ran"):
        redact_secrets(f"{text}token\n{VALUE}\n")


class TestTheKeywordLists:
    """The second search has its own copy of the keywords of two patterns."""

    def test_the_second_search_knows_every_keyword_of_the_patterns(self):
        """If this fails, a pattern changed and the lists above ``_overlapping_matches`` did not.

        A keyword that is missing there is not redacted after a match that ends in it.
        """
        words = {"bearer_token": "_TOKEN_WORDS", "secret_assignment": "_PASSWORD_WORDS"}
        # The patterns whose value goes on to the next blank.
        found = {
            name: re.sub(r"\(\?i\)(\(\?:[^()]*\)).*", r"\1", pattern.pattern)
            for name, pattern in secret_gate._SECRET_PATTERNS
            if r"\S" in pattern.pattern
        }
        assert found == {name: getattr(secret_gate, words[name]) for name in found}
        assert set(found) == set(words) == set(secret_gate._KEYWORD_AT_END)
        # Both expressions are built from the two lists.
        for name, keywords in found.items():
            assert keywords in secret_gate._KEYWORD_AT_END[name].pattern
            assert keywords in secret_gate._KEYWORD_OR_BLANK.pattern

    @pytest.mark.parametrize(
        "name, old, new",
        [
            ("bearer_token", "|token)", "|token|passkey)"),
            ("bearer_token", "(?:bearer", "(?:bearer|passkey"),
            ("secret_assignment", "|pwd)", "|pwd|passphrase)"),
            ("jwt", "eyJ", r"(?:jwt)\s\S{9,}|eyJ"),
        ],
    )
    def test_the_check_above_sees_a_new_keyword(self, monkeypatch, name, old, new):
        changed = [
            (key, re.compile(pattern.pattern.replace(old, new, 1)) if key == name else pattern)
            for key, pattern in secret_gate._SECRET_PATTERNS
        ]
        assert changed != secret_gate._SECRET_PATTERNS
        monkeypatch.setattr(secret_gate, "_SECRET_PATTERNS", changed)
        with pytest.raises((AssertionError, KeyError), match=name):
            self.test_the_second_search_knows_every_keyword_of_the_patterns()


def _visible(text, offsets):
    """Offsets into the text without any invisible character."""
    content = _strip_invisible_inside_matches(text)
    return {len(_strip_invisible(content[:i])) for i in offsets if _strip_invisible(content[i])}


class TestVaultReport:
    """What the vault tells the operator about a chain."""

    CHAIN = names("api_token", 2) + VALUE + "\n"

    def test_an_added_span_starts_at_the_line_that_needs_it(self):
        found = fingerprint_secrets(f"awspwd:secret\n{AWS_VALUE}\u2060,")
        assert [span.text for span in found._added] == [f"{AWS_VALUE}\u2060,"]

    def test_an_added_span_needs_its_own_acceptance(self):
        found = fingerprint_secrets(self.CHAIN)
        first, second = found.fingerprints
        assert first == cascade(self.CHAIN)[3][0]
        text, matches = found.render([first])
        assert (
            text
            == "prod/payments-svc-000/api_token\nprod/payments-svc-001/api_[REDACTED:bearer_token]\n"
        )
        # The two share the second keyword, so neither is served whole.
        assert [match.passed for match in matches] == [False, False]
        assert [match.accepted for match in matches] == [True, False]
        assert [match.blocked_by for match in matches] == ["bearer_token", None]
        text, matches = found.render([second])
        assert text == f"prod/payments-svc-000/api_[REDACTED:bearer_token]\n{VALUE}\n"
        assert [match.passed for match in matches] == [False, False]
        assert [match.blocked_by for match in matches] == [None, "bearer_token"]
        text, matches = found.render([first, second])
        assert text == self.CHAIN
        assert all(match.passed and match.blocked_by is None for match in matches)
        # A match that is not accepted names no other one.
        _text, matches = found.render(())
        assert [(match.passed, match.blocked_by) for match in matches] == [(False, None)] * 2
        # The object can be rendered again with less.
        assert found.render(()) == redact_secrets_with_acceptances(self.CHAIN, ())

    def test_the_fingerprint_is_of_the_text_as_it_is(self):
        text = f"api_token\nprod/x_{'pass'}word: hunter2\u200bhunter2x\ndone"
        for case in (self.CHAIN, text, f"aws secret\n{AWS_VALUE[:35]}token\n{VALUE}\n"):
            for span in fingerprint_secrets(case)._added:
                assert span.text in case or "\u200b" in case
                assert span.pair == (span.pattern, span_sha256(span.text))

    @staticmethod
    def report(text, *accepted):
        """The matches when those of the patterns or pairs in ``accepted`` are accepted."""
        found = fingerprint_secrets(text)
        pairs = [pair for pair in found.fingerprints if pair[0] in accepted or pair in accepted]
        return found.render(pairs)

    def test_a_match_that_only_touches_an_added_span_is_served(self):
        text = f"api_key\n{KEY_ID}api_key\t{VALUE}"
        outer, added = fingerprint_secrets(text).fingerprints[1:]
        result, matches = self.report(text, "aws_access_key", outer)
        assert result == f"api_key\n{KEY_ID}{M_TOKEN}"
        assert [(match.passed, match.blocked_by) for match in matches] == [
            (True, None),
            (False, "bearer_token"),
            (False, None),
        ]

    @pytest.mark.parametrize("share", [1, 2], ids=["cascade", "every second"])
    def test_the_work_grows_with_the_length(self, monkeypatch, share):
        """Each accepted span was once compared with each one that blocks."""
        reads = 0

        class CountedSpan(secret_gate._Span):
            __slots__ = ()

            def __getattribute__(self, name):
                nonlocal reads
                reads += 1
                return super().__getattribute__(name)

        monkeypatch.setattr(secret_gate, "_Span", CountedSpan)

        def work(size):
            """How often ``render`` reads a span, for a text of ``size`` parts of each kind."""
            nonlocal reads
            values = "".join(f"pwd=a{i:06}\n" for i in range(size))
            text = values + "\n" + names("api_token", size)
            found = fingerprint_secrets(text)
            accepted = cascade(text)[3] if share == 1 else found.fingerprints[::share]
            reads = 0
            _result, matches = found.render(accepted)
            assert any(match.passed for match in matches)
            assert any(match.blocked_by for match in matches)
            return reads

        # Linear is 4 and quadratic is 16.
        small, large = work(100), work(400)
        assert small > 100, "the spans must be counted"
        assert large < 5 * small, (small, large)

    def test_a_long_span_blocks_after_a_shorter_one_inside_it(self):
        context = VALUE[:31] + "aws" + "Secret"
        text = f"aws secret token\r{context}={AWS_VALUE}{KEY_ID}"
        _result, matches = self.report(text, "aws_access_key")
        assert (matches[0].passed, matches[0].blocked_by) == (False, "bearer_token")

    def test_a_match_right_after_an_added_span_is_served(self):
        text = f"token\n{KEY_ID}bearer\n{PEM_HEADER}"
        key_id, header, first, second = fingerprint_secrets(text).fingerprints
        result, matches = self.report(text, header, first, second)
        assert result == f"token\n{M_KEY_ID}bearer\n{PEM_HEADER}"
        assert [match.passed for match in matches] == [False, True, True, True]

    def test_the_first_span_that_blocks_is_named(self):
        """Also when it is long and others that end before it start later."""
        text = names("api_token", 3) + VALUE + f" x\napi_key\nprod/x_{PWD}: hunter2x\n"
        found = fingerprint_secrets(text)
        for size in range(3):
            for accepted in itertools.combinations(found.fingerprints, size + 1):
                _result, matches = found.render(accepted)
                hidden = [span for span, _text in found._hidden(found._text, found._runs)]
                blocking = [span for span in found._added if span.pair not in accepted]
                for span, match in zip((*found._spans, *found._added), matches):
                    others = [*hidden, *blocking] if span in found._added else blocking
                    if match.accepted and span.parent is None:
                        overlap = [o for o in others if o.start < span.end and span.start < o.end]
                        assert match.passed == (not overlap)
                        assert match.blocked_by == (overlap[0].pattern if overlap else None)

    def test_two_added_spans_that_share_a_keyword_need_each_other(self):
        """The output hides the shared keyword, so neither is served as fingerprinted."""
        pat = "gh" + "p_" + "a1" * 18 + "token"
        text = f"{names('api_token', 2)}{pat}\n{VALUE}\n"
        found = fingerprint_secrets(text)
        inner, chain, first, second = found.fingerprints
        assert len(found._added) == 2
        for missing, shown in ((first, VALUE), (second, pat[:-5])):
            result, matches = found.render({inner, chain, first, second} - {missing})
            assert shown in result
            assert M_TOKEN in result
            reports = [(match.passed, match.blocked_by) for match in matches[2:]]
            refused = (False, None), (False, "bearer_token")
            assert reports == list(refused if missing == first else refused[::-1])
        result, matches = found.render(found.fingerprints)
        assert result == text
        assert all(match.passed and match.blocked_by is None for match in matches)

    def test_an_accepted_added_span_opens_no_other_one(self):
        other = names("api_token", 2) + VALUE[::-1]
        text = f"{self.CHAIN}\n{other}\n"
        first, second, added, _other = fingerprint_secrets(text).fingerprints
        result, _matches = self.report(text, first, second, added)
        assert VALUE in result
        assert VALUE[::-1] not in result

    def test_the_nearest_match_that_is_not_accepted_is_named(self):
        """As in the cascade before: the parent, and the match that blocks."""
        text = f"passwd=api_key {'xo'}xa-6-{VALUE}"
        _result, matches = self.report(text, "slack_token", "bearer_token")
        assert [(m.enclosed_by, m.blocked_by) for m in matches] == [
            ("bearer_token", "secret_assignment"),
            ("secret_assignment", "secret_assignment"),
            (None, None),
        ]
        # A key ID whose marker is the context of an AWS secret, in a token.
        _result, matches = self.report(f'token\r{KEY_ID}"{AWS_VALUE}', "aws_access_key")
        assert [m.enclosed_by for m in matches] == ["aws_secret_access_key", "bearer_token", None]

    def test_a_line_end_in_a_match_has_one_fingerprint(self):
        line_feed = fingerprint_secrets(f"api_key\n{VALUE}").fingerprints
        assert line_feed == fingerprint_secrets(f"api_key\r{VALUE}").fingerprints
        assert line_feed == fingerprint_secrets(f"api_key\r\n{VALUE}").fingerprints

    @pytest.mark.parametrize(
        "text, patterns",
        [
            # A line start is after its line end, and is one only inside a match.
            (f"\u2060api_key\n{VALUE}", [M_TOKEN]),
            (f"api_key\nprod/payments/api_key:\n{VALUE}\u2060", [M_TOKEN, M_TOKEN]),
            # A match that goes over a line start counts for the matches that start inside it.
            (
                f"awssecret:t\n{AWS_VALUE}\u00ad{PEM_HEADER}",
                [M_AWS, M_PEM, M_PASSWORD],
            ),
            # An invisible character before a match is not a part of it.
            (
                f"api_key\nzQzGzapi-\u200bkey:\u2060:\r\u2060{PEM_HEADER}",
                [M_PEM, M_TOKEN, M_TOKEN],
            ),
            # Each AWS secret is listed for its first contexts, not for every one.
            (
                f"awssecret\r{AWS_VALUE[:26]}awsaccessQQQQQ:\u00adSecretAccessKey={AWS_VALUE}",
                [M_AWS, M_AWS, M_AWS],
            ),
        ],
    )
    def test_the_exact_fingerprints(self, text, patterns):
        found = fingerprint_secrets(text).fingerprints
        assert [f"[REDACTED:{name}]" for name, _digest in found] == patterns


def test_a_match_that_cuts_a_marker_covers_all_that_the_marker_stands_for():
    """No pattern ends inside a marker now. If one ever does, it must not show the rest."""
    text = "aa key=abcdefgh bb"
    for case, cut in enumerate((r"aa \[RED", r"rst\] bb", r"DAC")):
        now, runs, _spans = _cascade_step("first", re.compile(r"key=\w+"), text, [])
        now, runs, spans = _cascade_step("second", re.compile(cut), now, runs)
        assert now == re.sub(cut, "[REDACTED:second]", "aa [REDACTED:first] bb")
        for start, end, span in runs:
            assert now[start:end] in span.marker
        # The parts of the marker that are left stand for all of it, and so does a cut one.
        key, end = text.index("key"), text.index(" bb")
        hidden = {i for *_, span in runs for i in range(span.start, span.end)}
        assert hidden >= set(range(key, end))
        assert (spans[0].start, spans[0].end) == {0: (0, end), 1: (key, len(text)), 2: (key, end)}[
            case
        ]


def test_merged_ranges():
    assert _merged([(5, 6), (0, 9), (9, 10), (12, 13)]) == [(0, 10), (12, 13)]


class TestFindSecretMatches:
    """The other user of the second search."""

    def test_the_matches_of_one_pattern_are_in_order(self):
        text = f"bearer\n{VALUE}token=\ntoken={VALUE}"
        assert [line for _name, line, _text in find_secret_matches(text)] == [1, 2]

    def test_a_long_match_counts_after_a_shorter_one_inside_it(self):
        text = f"api_key\nJOa0=e36U5jVpwd:\n{PEM_HEADER}pwd=Q0pwd:\nhunter2"
        lines = [line for name, line, _ in find_secret_matches(text) if name[:7] == "secret_"]
        assert lines == [2, 3]

    def test_the_match_that_goes_furthest_over_a_line_counts(self):
        text = f"pwd:aws secret\r{AWS_VALUE[:9]}awsaccess{AWS_VALUE[18:]}"
        names_found = [name for name, _line, _text in find_secret_matches(text)]
        assert names_found == ["aws_secret_access_key", "secret_assignment"]

    def test_every_line_of_a_chain_is_in_a_match(self):
        found = find_secret_matches(names("api_token", 2) + VALUE)
        assert [(name, line) for name, line, _ in found] == [
            ("bearer_token", 1),
            ("bearer_token", 2),
        ]
        assert VALUE in found[1][2]

    def test_an_aws_secret_is_not_read_again_from_every_word_of_its_context(self):
        text = f"secret:\nawsecretAccessKey:{AWS_VALUE}{KEY_ID}"
        names_found = [name for name, _line, _text in find_secret_matches(text)]
        assert names_found == ["aws_access_key", "secret_assignment"]

    def test_a_long_value_full_of_keywords_is_read_once(self):
        """Trying every keyword in it would read it to its end each time."""
        pattern = dict(_SECRET_PATTERNS)["bearer_token"]
        text = "token:" * 50_000
        assert len(list(_overlapping_matches("bearer_token", pattern, text))) == 1
