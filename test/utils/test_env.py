"""Tests for CAO environment variable utilities."""

import os
import tempfile
from pathlib import Path

import pytest
from hypothesis import given
from hypothesis import strategies as st

from cli_agent_orchestrator.utils import env as env_utils


def test_load_env_vars_returns_values_from_existing_file(tmp_path, monkeypatch):
    """load_env_vars should parse key-value pairs from the managed env file."""
    env_file = tmp_path / ".env"
    env_file.write_text("API_KEY=secret\nBASE_URL=http://localhost:27124\n")
    monkeypatch.setattr(env_utils, "CAO_ENV_FILE", env_file)

    assert env_utils.load_env_vars() == {
        "API_KEY": "secret",
        "BASE_URL": "http://localhost:27124",
    }


def test_load_env_vars_returns_empty_dict_when_file_missing(tmp_path, monkeypatch):
    """Missing env files should be treated as empty."""
    monkeypatch.setattr(env_utils, "CAO_ENV_FILE", tmp_path / ".env")

    assert env_utils.load_env_vars() == {}


def test_load_env_vars_returns_empty_dict_for_empty_file(tmp_path, monkeypatch):
    """Empty env files should not raise and should return no values."""
    env_file = tmp_path / ".env"
    env_file.write_text("")
    monkeypatch.setattr(env_utils, "CAO_ENV_FILE", env_file)

    assert env_utils.load_env_vars() == {}


def test_resolve_env_vars_substitutes_known_values(tmp_path, monkeypatch):
    """Known placeholders should resolve from the managed env file."""
    env_file = tmp_path / ".env"
    env_file.write_text("API_KEY=secret\n")
    monkeypatch.setattr(env_utils, "CAO_ENV_FILE", env_file)

    assert env_utils.resolve_env_vars("token=${API_KEY}") == "token=secret"


def test_resolve_env_vars_leaves_unknown_values_intact(tmp_path, monkeypatch):
    """Unknown placeholders should remain visible for debugging."""
    monkeypatch.setattr(env_utils, "CAO_ENV_FILE", tmp_path / ".env")

    assert env_utils.resolve_env_vars("token=${MISSING_KEY}") == "token=${MISSING_KEY}"


def test_resolve_env_vars_is_passthrough_without_placeholders(tmp_path, monkeypatch):
    """Text without placeholders should be returned unchanged."""
    env_file = tmp_path / ".env"
    env_file.write_text("API_KEY=secret\n")
    monkeypatch.setattr(env_utils, "CAO_ENV_FILE", env_file)

    text = "plain text without substitutions"
    assert env_utils.resolve_env_vars(text) == text


def test_resolve_env_vars_supports_partial_resolution(tmp_path, monkeypatch):
    """Known placeholders should resolve while unknown placeholders remain intact."""
    env_file = tmp_path / ".env"
    env_file.write_text("KNOWN=value\n")
    monkeypatch.setattr(env_utils, "CAO_ENV_FILE", env_file)

    resolved = env_utils.resolve_env_vars("known=${KNOWN} unknown=${UNKNOWN}")
    assert resolved == "known=value unknown=${UNKNOWN}"


@pytest.mark.parametrize(
    "text, expected",
    [
        ("Never print $API_KEY.", "Never print $API_KEY."),
        ('aws --region "$REGION"', 'aws --region "$REGION"'),
        ("echo $$ > pid", "echo $$ > pid"),
        ("$$API_KEY", "$$API_KEY"),
        ("${API_KEY:-none} ${API KEY}", "${API_KEY:-none} ${API KEY}"),
        ("pid $$, key ${API_KEY}", "pid $$, key secret"),
        ("$$${API_KEY}", "$$secret"),
        ("$${API_KEY}", "${API_KEY}"),
        ("$${UNSET}", "${UNSET}"),
    ],
)
def test_resolve_env_vars_replaces_only_the_braced_form(tmp_path, monkeypatch, text, expected):
    """A profile body is a prompt, so shell variables and ``$$`` in it are plain text."""
    env_file = tmp_path / ".env"
    env_file.write_text("API_KEY=secret\nREGION=eu-west-1\n")
    monkeypatch.setattr(env_utils, "CAO_ENV_FILE", env_file)

    assert env_utils.resolve_env_vars(text) == expected


def test_substitute_placeholders_does_not_expand_a_value_again():
    """A value is data: dollar signs and placeholders in it are kept."""
    values = {"A": "${B} $B $$", "B": "secret"}
    assert env_utils.substitute_placeholders("${A}", values) == "${B} $B $$"


# What a piece of a profile must become when only A is set.
_PIECES = {
    "${A}": "1",
    "${UNSET}": "${UNSET}",
    "$${A}": "${A}",
    "$A": "$A",
    "$$": "$$",
    "$": "$",
    "{A}": "{A}",
    "${A:-x}": "${A:-x}",
    "${}": "${}",
    "text": "text",
}


@given(
    st.lists(st.sampled_from(sorted(_PIECES)), max_size=12), st.sampled_from([" ", "\n", "/", '"'])
)
def test_each_piece_of_a_profile_is_resolved_on_its_own(pieces, separator):
    """Invariant: only ``${A}`` becomes the value, whatever stands around it."""
    resolved = env_utils.substitute_placeholders(separator.join(pieces), {"A": "1"})
    assert resolved == separator.join(_PIECES[piece] for piece in pieces)


def test_resolve_env_vars_does_not_read_process_environment(tmp_path, monkeypatch):
    """Resolution should only use the managed env file, not os.environ."""
    monkeypatch.setattr(env_utils, "CAO_ENV_FILE", tmp_path / ".env")
    monkeypatch.setenv("HOME", "/should/not/be/used")

    assert env_utils.resolve_env_vars("home=${HOME}") == "home=${HOME}"
    assert os.environ["HOME"] == "/should/not/be/used"


def test_set_env_var_creates_file_when_missing(tmp_path, monkeypatch):
    """set_env_var should create the env file and write the key."""
    env_file = tmp_path / "nested" / ".env"
    monkeypatch.setattr(env_utils, "CAO_ENV_FILE", env_file)

    env_utils.set_env_var("API_KEY", "secret")

    assert env_file.exists()
    assert env_utils.load_env_vars() == {"API_KEY": "secret"}


def test_set_env_var_creates_file_with_owner_only_permissions(tmp_path, monkeypatch):
    """Newly created env files must be owner-readable/writable only (0600)."""
    env_file = tmp_path / ".env"
    monkeypatch.setattr(env_utils, "CAO_ENV_FILE", env_file)

    env_utils.set_env_var("SECRET", "value")

    assert env_file.stat().st_mode & 0o777 == 0o600


def test_set_env_var_updates_existing_key(tmp_path, monkeypatch):
    """set_env_var should overwrite existing keys."""
    env_file = tmp_path / ".env"
    env_file.write_text("API_KEY=old\n")
    monkeypatch.setattr(env_utils, "CAO_ENV_FILE", env_file)

    env_utils.set_env_var("API_KEY", "new")

    assert env_utils.load_env_vars() == {"API_KEY": "new"}


@given(
    st.lists(
        st.sampled_from(
            ["${OTHER}", "${FROM_SHELL}", "${UNSET}", "${UNSET:-x}", "${", "}", "$", "$OTHER"]
            + ["'", '"', "\\", "#", "=", " ", "\n", "ü", "text"]
        ),
        max_size=8,
    ).map("".join)
)
def test_a_stored_value_is_read_back_as_written(value):
    """Invariant: a value is data, so what ``set_env_var`` stores is what is read back.

    No part of it is replaced from another managed variable or the process environment.
    """
    with tempfile.TemporaryDirectory() as folder, pytest.MonkeyPatch.context() as patch:
        patch.setattr(env_utils, "CAO_ENV_FILE", Path(folder) / ".env")
        patch.setenv("FROM_SHELL", "from-the-shell")
        env_utils.set_env_var("OTHER", "other")
        env_utils.set_env_var("API_KEY", value)

        assert env_utils.load_env_vars() == {"OTHER": "other", "API_KEY": value}


def test_a_placeholder_in_a_value_reaches_the_profile_as_written(tmp_path, monkeypatch):
    """A profile gets the stored secret, not one with a part cut out of it."""
    monkeypatch.setattr(env_utils, "CAO_ENV_FILE", tmp_path / ".env")
    monkeypatch.setenv("FROM_SHELL", "from-the-shell")
    env_utils.set_env_var("API_KEY", "a${UNSET}b${FROM_SHELL}c")

    assert env_utils.resolve_env_vars("key=${API_KEY}") == "key=a${UNSET}b${FROM_SHELL}c"


@given(st.text(st.characters(exclude_categories=[]), max_size=12))
def test_a_name_is_refused_or_read_back_as_given(key):
    """Invariant: ``set_env_var`` stores exactly the name it was given, or changes nothing."""
    with tempfile.TemporaryDirectory() as folder, pytest.MonkeyPatch.context() as patch:
        env_file = Path(folder) / ".env"
        patch.setattr(env_utils, "CAO_ENV_FILE", env_file)
        env_utils.set_env_var("API_KEY", "real")
        before = env_file.read_bytes()
        try:
            env_utils.set_env_var(key, "new")
        except ValueError:
            assert env_file.read_bytes() == before
        else:
            assert env_utils.load_env_vars() == {"API_KEY": "real", key: "new"}


@pytest.mark.parametrize(
    "key", ["API_KEY=oops", "", "MY KEY", "#note", "A#B", "'quoted", "A\n", "\ufeffA", "BAD\udcff"]
)
def test_set_env_var_refuses_a_name_it_cannot_read_back(tmp_path, monkeypatch, key):
    """A refused name leaves the stored values as they were."""
    monkeypatch.setattr(env_utils, "CAO_ENV_FILE", tmp_path / ".env")
    env_utils.set_env_var("API_KEY", "real")

    with pytest.raises(ValueError, match="Invalid env var name"):
        env_utils.set_env_var(key, "new")

    assert env_utils.load_env_vars() == {"API_KEY": "real"}


@pytest.mark.parametrize("key", ["api-key", "a.b", "1A", "export", "O'Brien", "ключ"])
def test_set_env_var_keeps_accepting_names_it_can_read_back(tmp_path, monkeypatch, key):
    """Only names that cannot be read back are refused, not every unusual one."""
    monkeypatch.setattr(env_utils, "CAO_ENV_FILE", tmp_path / ".env")

    env_utils.set_env_var(key, "value")

    assert env_utils.load_env_vars() == {key: "value"}


def test_unset_env_var_removes_key(tmp_path, monkeypatch):
    """unset_env_var should remove existing keys without affecting others."""
    env_file = tmp_path / ".env"
    env_file.write_text("API_KEY=secret\nBASE_URL=http://localhost\n")
    monkeypatch.setattr(env_utils, "CAO_ENV_FILE", env_file)

    env_utils.unset_env_var("API_KEY")

    assert env_utils.load_env_vars() == {"BASE_URL": "http://localhost"}


def test_unset_env_var_noop_when_key_not_in_file(tmp_path, monkeypatch):
    """Unsetting a nonexistent key from an existing file should not raise."""
    env_file = tmp_path / ".env"
    env_file.write_text("OTHER_KEY=value\n")
    monkeypatch.setattr(env_utils, "CAO_ENV_FILE", env_file)

    env_utils.unset_env_var("MISSING_KEY")

    assert env_utils.load_env_vars() == {"OTHER_KEY": "value"}


def test_list_env_vars_returns_current_contents(tmp_path, monkeypatch):
    """list_env_vars is a semantic alias for loading current env values."""
    env_file = tmp_path / ".env"
    env_file.write_text("API_KEY=secret\n")
    monkeypatch.setattr(env_utils, "CAO_ENV_FILE", env_file)

    assert env_utils.list_env_vars() == {"API_KEY": "secret"}
