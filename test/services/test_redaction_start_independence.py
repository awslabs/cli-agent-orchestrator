"""What ``redact_secrets`` hides must not depend on where the text starts.

A value can end in a keyword: in a list of names such as ``prod/db/api_token``, each name is
the value of the one before. The property: if a value is redacted when the text starts at the
line of its keyword, it is redacted in any longer text too.
"""

import random
import re
import string

import pytest

from cli_agent_orchestrator.services.secret_gate import (
    _SECRET_PATTERNS,
    _strip_invisible,
    find_secret_matches,
    fingerprint_secrets,
    redact_secrets,
    redact_secrets_with_acceptances,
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
        text = f"aws secret aws{between}{first}\n{AWS_VALUE}\n"
        assert AWS_VALUE not in redact_secrets(text[text.index("aws", 1) :])[0]
        assert AWS_VALUE not in redact_secrets(text)[0]


class TestAcrossPatterns:
    """A match of one pattern must not use up what a later pattern needs."""

    def test_the_keyword_of_a_password_ends_the_value_of_a_token(self):
        text = "api_token\nprod/payments/db_password: hunter2hunter2\ndone"
        assert redact_secrets(text) == (
            "api_[REDACTED:bearer_token][REDACTED:secret_assignment]\ndone",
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

    def test_a_blank_in_the_kept_text_does_not_end_a_value(self):
        """The kept text of the AWS match has a blank, and the marker in its place has none.

        The pair below it is for a chain, which main does not hide at all.
        """
        text = f"api_key\n{KEY_ID}\raws access x {AWS_VALUE}'{VALUE}\n"
        assert VALUE not in redact_secrets(text)[0]
        assert VALUE not in redact_secrets(names("api_token", 2) + VALUE + "\n" + text)[0]

    @pytest.mark.parametrize("line_end", ["\r", "\r\n"], ids=["CR", "CRLF"])
    def test_a_token_ends_after_the_separator_of_a_password_in_the_kept_text(self, line_end):
        line = f"{AWS_VALUE[:32]}password: hunter2x\n"
        text = f"api_key\nprod/payments/aws_secret aws{line_end}{line}"
        assert "hunter2x" not in redact_secrets(line)[0]
        assert "hunter2x" not in redact_secrets(text)[0]

    def test_a_match_that_starts_after_a_marker_keeps_its_own_end(self):
        """The first token match takes over the kept text that the second one starts in."""
        pat = "gh" + "p_" + "a1" * 18 + "token"
        text = f"token: {pat}\nprod/payments/pwd=\nhunter2x=\n"
        assert "hunter2x" not in redact_secrets(text[text.index("prod") :])[0]
        assert "hunter2x" not in redact_secrets(text)[0]

    def test_kept_text_does_not_make_a_gap_longer(self):
        """The marker of a key ID is a context for an AWS secret, up to a number of characters."""
        key_id = KEY_ID[:-5] + "TOKEN"
        for gap in (1, 15):
            text = f"{key_id}{'.' * (gap - 1)}={AWS_VALUE}\n"
            assert AWS_VALUE not in redact_secrets(text)[0], gap

    def test_a_match_that_starts_in_the_kept_text_leaves_the_rest_of_it(self):
        header = "ey" + "J" + "a1B" * 12 + "c"
        line = f"api_key=\n{header}{JWT_REST}={VALUE}\n"
        assert VALUE not in redact_secrets(line)[0]
        for before in (KEY_ID + "\r", "aws secret\r"):
            assert VALUE not in redact_secrets(before + line)[0], before

    def test_an_aws_secret_is_the_first_part_of_a_token_of_another_kind(self):
        header = "ey" + "J" + "a1B" * 12 + "c"
        assert len(header) == 40
        result, fired = redact_secrets(f"aws secret\n{header}{JWT_REST}\n")
        assert result == "[REDACTED:aws_secret_access_key][REDACTED:jwt]\n"
        assert fired == ["aws_secret_access_key", "jwt"]

    def test_text_joined_to_a_marker_stays_hidden_after_a_chain(self):
        """The header has a blank, so only its marker makes the rest part of the value."""
        rest = "MIIEvQ" + "x7" * 10
        line = f"prod/payments/db_password: {PEM_HEADER}{rest}\n"
        for count in range(4):
            assert rest not in redact_secrets(names("api_token", count) + line)[0], count

    def test_kept_text_is_carried_over_the_patterns_between(self):
        """More than one kept text, with matches of other patterns around them."""
        secret = AWS_VALUE[:35] + "token"
        pat = "gh" + "p_" + "a1" * 18
        block = f"aws secret\n{secret}\n{VALUE}\n{pat} ok\n"
        result = redact_secrets(f"{pat} first\n{block * 3}")[0]
        one = (
            "[REDACTED:aws_secret_access_key][REDACTED:bearer_token]\n" "[REDACTED:github_pat] ok\n"
        )
        assert result == "[REDACTED:github_pat] first\n" + one * 3

    @pytest.mark.parametrize("word", ["password", "passwd", "secret", "pwd", "PWD"])
    @pytest.mark.parametrize("separator", ["= ", ":\n"])
    def test_each_password_word_can_end_a_token(self, word, separator):
        text = f"token\nprod/payments/auth_{word}{separator}hunter2x\n"
        assert "hunter2x" not in redact_secrets(text)[0]

    @pytest.mark.parametrize("word", ["bearer", "api_key", "api-key", "apikey", "token", "TOKEN"])
    @pytest.mark.parametrize("separator", ["", ":", "=:", "==="])
    def test_each_token_word_can_end_a_value(self, word, separator):
        """Its separator can begin in the match and go on after it."""
        text = f"apikey\t{VALUE}{word}{separator}\n{VALUE[::-1]}\n"
        assert VALUE[::-1] not in redact_secrets(text)[0]

    def test_the_kept_text_of_a_match_that_needs_kept_text(self):
        """Three patterns in a row: each finds its keyword at the end of the match before."""
        key = "sk-" + "ant-" + "a1" * 12 + "api-key"
        text = f"{key}\npayments-service/pwd= hunter2x\n"
        assert redact_secrets(text)[0] == (
            "[REDACTED:anthropic_api_key][REDACTED:bearer_token][REDACTED:secret_assignment]\n"
        )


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


class TestInvisibleCharactersThatCount:
    """An invisible character in a value counts for its shortest length, as on main."""

    SHORT = VALUE[:15]

    def test_it_counts_after_another_match_removed_it(self):
        line = f"{AWS_VALUE[:35]}token=\u00ad{self.SHORT}\n"
        assert self.SHORT not in redact_secrets(line)[0]
        assert self.SHORT not in redact_secrets(f"aws_secret=\n{line}")[0]

    def test_it_does_not_hide_the_keyword_at_the_end_of_a_match(self):
        line = f"\ufeff\ufeff\ufeffprod/db/pwd:\u200b {self.SHORT}\n"
        assert self.SHORT not in redact_secrets(line)[0]
        assert self.SHORT not in redact_secrets(f"token\n{line}")[0]

    def test_an_accepted_token_stays_blocked(self):
        jwt = "ey" + "J" + "a1" * 6 + JWT_REST
        line = f"prod/payments/api_token = \n{jwt}\ufeff:\n"
        for text in (line, f"api_token\n{line}"):
            pairs = [pair for pair in fingerprint_secrets(text).fingerprints if pair[0] == "jwt"]
            assert len(pairs) == 1
            assert jwt not in redact_secrets_with_acceptances(text, pairs)[0]

    def test_it_counts_for_a_password_too(self):
        text = "secret='pwd\u200b= hunter2x\n"
        assert redact_secrets(text)[0] == "[REDACTED:secret_assignment]\n"

    def test_it_counts_after_a_keyword_in_the_kept_text(self):
        """The value of the token has 15 other characters, and its keyword is in a marker."""
        text = "gl" + f"pat-{VALUE[:17]}token\nprod-dbase-pwd\u200b=\nhunter2x\n"
        assert redact_secrets(text) == (
            "[REDACTED:gitlab_pat][REDACTED:bearer_token][REDACTED:secret_assignment]\n",
            ["gitlab_pat", "bearer_token", "secret_assignment"],
        )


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

    @INVISIBLE
    def test_it_ends_a_secret_that_only_a_nested_match_goes_past(self, hidden):
        """An accepted key in the context stays blocked by the secret."""
        text = f"{KEY_ID}pwd=secret= {AWS_VALUE}{hidden}{self.TAIL}\n"
        pairs = [
            pair for pair in fingerprint_secrets(text).fingerprints if pair[0] == "aws_access_key"
        ]
        assert len(pairs) == 1
        redacted = redact_secrets_with_acceptances(text, pairs)[0]
        assert KEY_ID not in redacted
        assert self.TAIL not in redacted

    @INVISIBLE
    def test_it_still_ends_the_secret_after_an_earlier_marker(self, hidden):
        """The marker of the key ID is what makes the context, and moves the text after it."""
        text = f"{KEY_ID}=SECRET:passwd= {AWS_VALUE}{hidden}x\n"
        assert redact_secrets(text)[0].startswith("[REDACTED:[REDACTED:aws_secret_access_key]")

    @INVISIBLE
    def test_a_secret_found_only_without_it_takes_no_keyword(self, hidden):
        rest = f"-{self.TAIL}"
        text = f"{KEY_ID[:-6]}APIKEY:{KEY_ID}apikey\n{hidden}{AWS_VALUE}{rest}\n"
        assert self.TAIL not in redact_secrets(text)[0]

    @INVISIBLE
    def test_a_longer_value_takes_no_part_of_another_token(self, hidden):
        """The token before it ends in the "aws" of the context."""
        text = f"{'gl'}pat-{VALUE[:17]}aws secret token={AWS_VALUE}{hidden}{self.TAIL}\n"
        redacted = redact_secrets(text)[0]
        assert VALUE[:17] not in redacted
        assert self.TAIL not in redacted

    @INVISIBLE
    def test_a_keyword_cut_by_another_token_does_not_change_what_ends_it(self, hidden):
        """The "api" is part of the token. Before that is redacted, "api-key" is a keyword."""
        line = f"{KEY_ID}={AWS_VALUE}{hidden}x\n"
        assert AWS_VALUE not in redact_secrets(line)[0]
        assert AWS_VALUE not in redact_secrets(f"{'gh'}u_{VALUE}xapi-key\n{line}")[0]

    @INVISIBLE
    def test_the_lines_before_do_not_change_what_ends_it(self, hidden):
        line = f"aws_secret_access_key=Bearer = {AWS_VALUE}{hidden}{self.TAIL}\n"
        assert self.TAIL not in redact_secrets(line)[0]
        assert self.TAIL not in redact_secrets(f"api_key\n{line}")[0]
        line = f"aws_secret_access_key = token=\n{hidden}{AWS_VALUE}{hidden}-{self.TAIL}\n"
        assert self.TAIL not in redact_secrets(line)[0]
        assert self.TAIL not in redact_secrets(f"bearer\n{line}")[0]


class TestTextAtTheStartOfAMatch:
    """What stands right before a match, with nothing between, is not in the match."""

    @pytest.mark.parametrize("hidden", ["\u200b", "\u00ad", "\ufeff"], ids=ascii)
    def test_an_invisible_character_there_still_counts(self, hidden):
        """The marker and the colon are one character too short for a token."""
        jwt = "ey" + "J" + "a1" * 6 + JWT_REST
        assert redact_secrets(f"token\n{hidden}{jwt}:\n") == (
            "[REDACTED:bearer_token]\n",
            ["jwt", "bearer_token"],
        )

    def test_kept_text_there_stays_before_the_match(self):
        """An accepted header stays blocked by the token that starts in the kept text."""
        text = f"api-key\n{KEY_ID}bearer\n\u200b{AWS_VALUE}{PEM_HEADER}\n"
        pairs = [
            pair for pair in fingerprint_secrets(text).fingerprints if pair[0] == "pem_private_key"
        ]
        assert len(pairs) == 1
        assert PEM_HEADER not in redact_secrets_with_acceptances(text, pairs)[0]

    def test_kept_text_there_stays_with_the_match(self):
        """The match of the password ends in a keyword too, which a longer one still needs."""
        token = "xo" + f"xp-5-{VALUE[:12]}api_key"
        value = f"aZ{'b3' * 14}Awssecret"
        text = f"aws access password={value}b\u200b{token}\n{VALUE[:16]}\n"
        assert VALUE[:16] not in redact_secrets(text)[0]

    def test_a_token_in_the_kept_text_is_part_of_the_password_around_it(self):
        secret = f"{AWS_VALUE[:35]}token"
        assert redact_secrets(f"aws\rsecret:TOKEN:{secret}-\n") == (
            "[REDACTED:aws_secret_access_key][REDACTED:secret_assignment]\n",
            ["aws_secret_access_key", "bearer_token", "secret_assignment"],
        )


def random_text(rng: random.Random) -> tuple[str, list[str]]:
    """Names, values and separators in a random order, and the values."""

    def run(length: int) -> str:
        return "".join(rng.choices(ALPHABET, k=length))

    keywords = (*TOKEN_WORDS, *PASSWORD_WORDS, "aws_secret")
    values: list[str] = []
    parts: list[str] = []
    for _ in range(rng.randrange(3, 10)):
        kind = rng.randrange(10)
        if kind < 4:
            parts.append(f"prod/{run(rng.choice((3, 12)))}/{rng.choice(keywords)}")
        elif kind == 4:
            values.append(run(20))
            parts.append(PEM_HEADER + values[-1])
        elif kind == 5:
            values.append(f"aZ{run(33)}{rng.choice(('token', run(5)))}")
            parts.append(values[-1])
        elif kind == 6:
            context = f"aZ{run(rng.choice((4, 14)))}aws{rng.choice(('Access', 'secret'))}{run(40)}"
            values += (context[:40], f"aZ{run(38)}", run(12))
            gap = f"{rng.choice(' :.')}{rng.choice(keywords)}{rng.choice('= ')}"
            parts.append(f"aws secret {values[-3]}{gap}{values[-2]}-{values[-1]}")
        elif kind == 7:
            values += (f"aZ{run(38)}", run(12))
            hidden = rng.choice("\u200b\u00ad\ufeff")
            gap = f"{rng.choice(keywords)}{rng.choice((' ', '=', chr(10)))}"
            gap += rng.choice(("", hidden))
            parts.append(f"aws secret {gap}{values[-2]}{hidden}{values[-1]}")
        else:
            values.append(run(rng.choice((8, 16, 32))))
            parts.append(values[-1])
        separator = rng.choice(("\n", "\n", "\r\n", "\r", " ", ": ", "=", ":\n", " = \n"))
        if rng.random() < 0.2:
            at = rng.randrange(len(separator) + 1)
            separator = separator[:at] + rng.choice("\u200b\u200d\ufeff") + separator[at:]
        parts.append(separator)
    return "".join(parts), values


def shown(text: str, values: list[str]) -> set[str]:
    result = _strip_invisible(redact_secrets(text)[0])
    return {value for value in values if value in result}


def test_no_value_depends_on_the_lines_before_its_keyword():
    rng = random.Random(20261230)
    hidden = 0
    for _ in range(1_500):
        text, values = random_text(rng)
        shown_in_full = shown(text, values)
        for line_end in re.finditer(r"\r\n|\r|\n", text):
            rest = text[line_end.end() :]
            here = [value for value in values if value in rest]
            shown_alone = shown(rest, here)
            hidden += len(here) - len(shown_alone)
            assert shown_in_full.intersection(here) <= shown_alone, ascii((text, rest))
    assert hidden > 1_000, "the texts must hold values that are redacted"


class TestSharedMatching:
    """The other users of the same matches."""

    def test_the_fingerprint_of_a_chain_covers_all_of_it(self):
        for text in (
            names("api_token", 4) + VALUE,
            "api_token\nprod/payments/db_password: hunter2hunter2\ndone",
            f"aws secret\n{AWS_VALUE[:35]}token\n{VALUE}\n",
        ):
            assert VALUE not in redact_secrets_with_acceptances(text, ())[0]
            assert "hunter2" not in redact_secrets_with_acceptances(text, ())[0]
            assert redact_secrets_with_acceptances(text, ())[0] == redact_secrets(text)[0]
            pairs = fingerprint_secrets(text).fingerprints
            assert redact_secrets_with_acceptances(text, pairs)[0] == text

    def test_every_line_of_a_chain_is_in_a_match(self):
        found = find_secret_matches(names("api_token", 2) + VALUE)
        assert [(name, line) for name, line, _ in found] == [
            ("bearer_token", 1),
            ("bearer_token", 2),
        ]
        assert VALUE in found[1][2]

    def test_a_long_value_full_of_keywords_is_one_match(self):
        """Trying every keyword in it would read it to its end each time."""
        from cli_agent_orchestrator.services.secret_gate import _find_matches

        pattern = dict(_SECRET_PATTERNS)["bearer_token"]
        text = "token:" * 50_000
        assert len(list(_find_matches("bearer_token", pattern, text))) == 1
