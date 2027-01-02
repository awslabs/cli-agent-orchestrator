"""``utils/start_failure.py``: a start failure's reason is declared by the exception raised."""

import pytest

from cli_agent_orchestrator.models.kiro_engine import KiroEngine
from cli_agent_orchestrator.providers.kiro_capabilities import KiroCapabilityError
from cli_agent_orchestrator.providers.kiro_identity import KiroAgentIdentityError
from cli_agent_orchestrator.providers.manager import ProviderManager
from cli_agent_orchestrator.utils.paths import WorkingDirectoryError
from cli_agent_orchestrator.utils.start_failure import (
    StartFailure,
    StartReason,
    declare,
    provider_not_ready_error,
    shell_not_ready_error,
    start_failure_of,
)


def test_a_failure_says_only_the_facts_it_has():
    assert StartFailure(StartReason.NAME_TAKEN).as_fields() == {"reason": "name_taken"}
    assert start_failure_of(
        provider_not_ready_error("x", provider="codex", follows_init_timeout=True)
    ).as_fields() == {
        "reason": "provider_not_ready",
        "provider": "codex",
        "init_timeout_follows_setting": True,
    }
    assert start_failure_of(shell_not_ready_error("x", provider="omp")).as_fields() == {
        "reason": "shell_not_ready",
        "provider": "omp",
    }


def test_the_headers_carry_only_the_declared_fields():
    assert StartFailure(StartReason.NAME_TAKEN).as_headers() == {"X-CAO-Start-Reason": "name_taken"}
    for follows, said in ((True, "true"), (False, "false")):
        assert start_failure_of(
            provider_not_ready_error("secret text", provider="codex", follows_init_timeout=follows)
        ).as_headers() == {
            "X-CAO-Start-Reason": "provider_not_ready",
            "X-CAO-Start-Provider": "codex",
            "X-CAO-Start-Init-Timeout-Follows-Setting": said,
        }
    # a provider that is not a type name (it could split a header) is left out
    assert StartFailure(
        StartReason.PROVIDER_FAILED, provider="x\r\nSet-Cookie: a"
    ).as_headers() == {"X-CAO-Start-Reason": "provider_failed"}


def test_a_wait_that_follows_the_setting_names_its_value_and_setting():
    """pr-review F4 on c2aa71df: the value the wait read, and whether it was the server's or the
    profile's, so a client names the setting to raise."""
    exc = provider_not_ready_error(
        "x",
        provider="kiro_cli",
        follows_init_timeout=True,
        init_timeout=60.0,
        init_timeout_setting="server",
    )
    assert start_failure_of(exc).as_headers() == {
        "X-CAO-Start-Reason": "provider_not_ready",
        "X-CAO-Start-Provider": "kiro_cli",
        "X-CAO-Start-Init-Timeout-Follows-Setting": "true",
        "X-CAO-Start-Init-Timeout-Seconds": "60",
        "X-CAO-Start-Init-Timeout-Setting": "server",
    }
    # a fixed wait names neither: the setting is not what to raise
    fixed = provider_not_ready_error(
        "x",
        provider="hermes",
        follows_init_timeout=False,
        init_timeout=60,
        init_timeout_setting="server",
    )
    assert start_failure_of(fixed).as_fields() == {
        "reason": "provider_not_ready",
        "provider": "hermes",
        "init_timeout_follows_setting": False,
    }


def test_the_init_timeout_headers_carry_only_a_whole_number_and_a_known_setting():
    for seconds in (0, -5, True):
        failure = StartFailure(StartReason.PROVIDER_NOT_READY, init_timeout_seconds=seconds)
        assert "X-CAO-Start-Init-Timeout-Seconds" not in failure.as_headers()
    odd = StartFailure(StartReason.PROVIDER_NOT_READY, init_timeout_setting="x\r\nA: b")  # type: ignore[arg-type]
    assert "X-CAO-Start-Init-Timeout-Setting" not in odd.as_headers()


@pytest.mark.parametrize(
    "exc, kind",
    [
        (
            provider_not_ready_error(
                "Codex initialization timed out", provider="codex", follows_init_timeout=True
            ),
            TimeoutError,
        ),
        (
            shell_not_ready_error("Shell initialization timed out after 60s", provider="omp"),
            TimeoutError,
        ),
        (declare(ValueError("taken"), StartFailure(StartReason.NAME_TAKEN)), ValueError),
    ],
    ids=["provider", "shell", "declared value error"],
)
def test_a_declared_builtin_keeps_its_type_and_text(exc, kind):
    """A failure record names the exception's type (``exception_type``): it must not change."""
    assert type(exc) is kind
    assert repr(exc).startswith(f"{kind.__name__}(")


@pytest.mark.parametrize(
    "exc",
    [ValueError("Session 'cao-a' already exists"), TimeoutError("Codex initialization timed out")],
    ids=["value error", "timeout error"],
)
def test_an_exception_that_declares_nothing_is_unknown_whatever_its_text(exc):
    """No text is read: a plain exception with a raise site's wording is still ``unknown``."""
    assert start_failure_of(exc).reason is StartReason.UNKNOWN


def test_a_wrapped_reason_is_not_looked_for():
    try:
        try:
            raise declare(ValueError("taken"), StartFailure(StartReason.NAME_TAKEN))
        except ValueError as inner:
            raise RuntimeError("wrapped") from inner
    except RuntimeError as outer:
        assert start_failure_of(outer).reason is StartReason.UNKNOWN


def test_a_broken_declaration_is_unknown():
    class Broken(Exception):
        def start_failure(self):
            raise KeyError("x")

    class Wrong(Exception):
        def start_failure(self):
            return "name_taken"

    wrong_attr = ValueError("x")
    wrong_attr.cao_start_failure = "name_taken"
    assert start_failure_of(Broken()).reason is StartReason.UNKNOWN
    assert start_failure_of(Wrong()).reason is StartReason.UNKNOWN
    assert start_failure_of(wrong_attr).reason is StartReason.UNKNOWN


def test_an_unknown_provider_is_provider_invalid():
    with pytest.raises(ValueError, match="^Unknown provider type: nope$") as raised:
        ProviderManager.provider_class("nope")
    assert type(raised.value) is ValueError
    assert start_failure_of(raised.value).reason is StartReason.PROVIDER_INVALID


@pytest.mark.parametrize(
    "exc, reason",
    [
        (WorkingDirectoryError("'/nope' is not a folder"), StartReason.DIRECTORY_MISSING),
        (KiroAgentIdentityError("fallback_agent", "a", "m"), StartReason.PROFILE_REFUSED),
        (KiroAgentIdentityError("agent_not_found", "a", "m"), StartReason.PROFILE_MISSING),
        (KiroAgentIdentityError("identity_mismatch", "a", "m"), StartReason.PROFILE_MISSING),
        (
            # the raise site's own reason, where one kind covers several causes (F5)
            KiroAgentIdentityError(
                "identity_mismatch", "a", "m", reason=StartReason.PROFILE_NOT_LOADED
            ),
            StartReason.PROFILE_NOT_LOADED,
        ),
        (KiroAgentIdentityError("header_not_found", "a", "m"), StartReason.IDENTITY_UNCONFIRMED),
        (KiroAgentIdentityError("a_new_kind", "a", "m"), StartReason.UNKNOWN),
    ],
    ids=["directory", "fallback", "not_found", "mismatch", "not_loaded", "header", "new_kind"],
)
def test_each_raise_site_class_declares_its_reason(exc, reason):
    assert start_failure_of(exc).reason is reason


@pytest.mark.parametrize(
    "kind", ["missing_executable", "timeout", "malformed_output", "unsupported_capability"]
)
def test_a_kiro_capability_refusal_is_a_kiro_cli_that_did_not_start(kind):
    failure = start_failure_of(KiroCapabilityError(kind, KiroEngine.V2, "m"))
    assert failure == StartFailure(StartReason.PROVIDER_FAILED, provider="kiro_cli")
