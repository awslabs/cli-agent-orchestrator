"""How long a Start may take, what the Shelf says when it runs out, and CAO's init timeouts.

The 504 a Start got at 30 s while CAO went on for 64 s and then refused it with
"Kiro CLI initialization timed out waiting for the agent prompt (engine=v2, profile='...')".
"""

from __future__ import annotations

import dataclasses
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import pytest
from cao_shelf.errors import START_UNKNOWN_MESSAGE, ShelfError
from cao_shelf.options import HostOptions
from cao_shelf_support import HERMES_OPTIONS, ActionsRig, validate, validate_hermes

STILL = (
    "CAO is still starting the session. It appears on the shelf if it starts; check the shelf "
    "before you start it again."
)


# The Hermes options without ``result_unknown`` (#2040): a Start CAO did not answer is then the
# ``cao_timeout`` with ``still_starting`` of ``start_wait_from_cao`` alone. With every Hermes option
# on it is ``result_unknown``, with the same reason (``test_with_result_unknown_...`` below).
NO_RESULT_UNKNOWN = dataclasses.replace(HERMES_OPTIONS, result_unknown=False)


def _rig(
    tmp_path: Path,
    health: Optional[Dict[str, Any]] = None,
    options: HostOptions = HERMES_OPTIONS,
) -> ActionsRig:
    r = ActionsRig(tmp_path, "busy", options=options)
    r.cao.health_extra = dict(health or {})
    return r.warm()


def _body(provider: Optional[str] = None, key: int = 7) -> Dict[str, Any]:
    out: Dict[str, Any] = {
        "idempotency_key": f"{key:032x}",
        "agent_profile": "analysis_supervisor",
        "working_directory": "/work/project",
    }
    if provider:
        out["provider"] = provider
    return out


def _start_timeouts(rig: ActionsRig) -> List[Optional[float]]:
    """The read timeout of every POST /sessions the writer sent."""
    seen: List[Tuple[str, str, Optional[float]]] = []
    real = rig.opener.open

    def spy(req: Any, timeout: Optional[float] = None) -> Any:
        seen.append((req.get_method(), req.full_url, timeout))
        return real(req, timeout=timeout)

    rig.opener.open = spy  # type: ignore[method-assign]
    rig.actions.start(_body())
    return [t for m, url, t in seen if m == "POST" and "/sessions?" in url]


def _refuse(rig: ActionsRig, status: int, detail: str) -> None:
    real = rig.cao._route

    def route(method: str, path: str, query: Dict[str, str], body: Any) -> Any:
        if method == "POST" and path == "/sessions":
            return status, {"detail": detail}
        return real(method, path, query, body)

    rig.cao._route = route  # type: ignore[method-assign]


def _start_error(rig: ActionsRig, provider: Optional[str] = None) -> ShelfError:
    with pytest.raises(ShelfError) as exc:
        rig.actions.start(_body(provider))
    return exc.value


# ------------------------------------------------------------------- from CAO's /health, reused
def test_health_value_sets_the_start_wait(tmp_path: Path) -> None:
    rig = _rig(tmp_path, {"provider_init_timeout": 120, "start_allowance_seconds": 540})
    assert rig.poller.start_allowance() == 540
    assert rig.actions.start_timeout() == 555


def test_older_cao_without_the_field_gets_the_fallback(tmp_path: Path) -> None:
    rig = _rig(tmp_path, {"provider_init_timeout": 120})
    assert rig.poller.start_allowance() is None
    health_reads = sum(1 for m, p, _ in rig.cao.calls if m == "GET" and p == "/health")
    assert _start_timeouts(rig) == [445.0]
    # the Start asked CAO nothing more than the session create
    assert sum(1 for m, p, _ in rig.cao.calls if m == "GET" and p == "/health") == health_reads
    assert [p for m, p, _ in rig.cao.calls if p.startswith("/agents/profiles/")] == []


@pytest.mark.parametrize("raw", [True, "60", 0, -5, 60.5, 86401, None, [60]])
def test_a_bad_health_value_is_not_believed(tmp_path: Path, raw: Any) -> None:
    rig = _rig(tmp_path, {"provider_init_timeout": raw})
    assert rig.poller.provider_init_timeout() is None
    assert rig.actions.start_timeout() == 445


def test_profiles_reply_says_the_start_wait(tmp_path: Path) -> None:
    rig = _rig(tmp_path, {"provider_init_timeout": 180, "start_allowance_seconds": 780})
    first = rig.actions.profiles()
    assert first["start_timeout_seconds"] == 795
    validate("actions.schema.json", first, "Profiles")
    # the profile list is cached; the wait follows CAO's latest health read
    rig.poller._st.start_allowance = 540
    again = rig.actions.profiles()
    assert again["start_timeout_seconds"] == 555
    assert again["profiles"] == first["profiles"]


def test_schema_checks_the_start_wait() -> None:
    import jsonschema

    ok = {"profiles": [], "start_timeout_seconds": 445}
    validate("actions.schema.json", ok, "Profiles")
    validate("actions.schema.json", {"profiles": []}, "Profiles")  # an older backend
    for bad in ({"profiles": [], "start_timeout_seconds": "445"}, {"profiles": [], "other": 1}):
        with pytest.raises(jsonschema.ValidationError):
            validate("actions.schema.json", bad, "Profiles")


# ------------------------------------------------------------------- when the wait still runs out
def test_start_timeout_says_cao_may_still_be_starting(tmp_path: Path) -> None:
    rig = _rig(tmp_path, options=NO_RESULT_UNKNOWN)
    rig.cao.mode = "slow"
    e = _start_error(rig)
    assert (e.code, e.http_status, e.retryable) == ("cao_timeout", 504, False)
    assert e.message == STILL
    assert e.detail == {"reason": "still_starting"}
    validate("errors.schema.json", e.envelope())
    assert e.envelope()["error"]["retryable"] is False


def test_with_result_unknown_a_start_cao_did_not_answer_is_result_unknown_still_starting(
    tmp_path: Path,
) -> None:
    """Every Hermes option on: #2040's ``result_unknown`` (the page keeps Start off on that machine
    until the start's time ran out), with #2048's reason (CAO may still be starting it)."""
    rig = _rig(tmp_path)
    rig.cao.mode = "slow"
    e = _start_error(rig)
    assert (e.code, e.http_status, e.retryable) == ("result_unknown", 502, False)
    assert e.message == START_UNKNOWN_MESSAGE
    assert e.detail == {"reason": "still_starting"}
    validate_hermes("errors.schema.json", e.envelope())


def test_a_same_key_start_after_the_timeout_goes_to_cao_with_that_key(tmp_path: Path) -> None:
    """A timed-out Start is not remembered as an answer: the retry reaches CAO, with the page's
    key, and CAO's idempotency decides (the slow fake never saw the first request)."""
    rig = _rig(tmp_path)
    rig.cao.mode = "slow"
    _start_error(rig)
    rig.cao.mode = "ok"
    out = rig.actions.start(_body())
    keys = [
        q.get("idempotency_key") for m, p, q in rig.cao.calls if m == "POST" and p == "/sessions"
    ]
    assert keys == [f"{7:032x}"]
    assert out["conductor_id"]


def _real_writer(rig: ActionsRig, port: int) -> None:
    """Start through the real loopback opener, as the Hermes host builds it, with a short read
    wait."""
    from cao_shelf.actions import CaoWriter

    rig.actions._factory = lambda url, obs: CaoWriter(
        f"http://127.0.0.1:{port}", observer=obs, connect_timeout_not_sent=True
    )
    rig.actions._start_wait = lambda *_: 0.3  # type: ignore[assignment,method-assign,return-value]


def test_a_read_timeout_on_a_real_socket_is_still_starting(tmp_path: Path) -> None:
    """The connection is made and the request sent; CAO (a listener that never answers) does
    not answer in time, so it may still be starting the session."""
    import socket

    rig = _rig(tmp_path, options=NO_RESULT_UNKNOWN)
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen(1)
        _real_writer(rig, listener.getsockname()[1])
        e = _start_error(rig)
    assert (e.code, e.retryable, e.detail) == ("cao_timeout", False, {"reason": "still_starting"})


def test_a_connect_timeout_is_unreachable_not_still_starting(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """pr-review F4 on #2048: a connection not made in time never reached CAO."""
    import cao_shelf.cao as cao_mod

    def no_connection(*args: Any, **kwargs: Any) -> Any:
        raise TimeoutError("timed out")

    rig = _rig(tmp_path)
    monkeypatch.setattr(cao_mod.socket, "create_connection", no_connection)
    _real_writer(rig, 9)
    e = _start_error(rig)
    assert (e.code, e.http_status, e.retryable) == ("cao_unreachable", 502, True)
    assert e.message == "CAO is not reachable"
    assert e.not_sent and e.detail is None


def test_a_refused_connection_is_unreachable(tmp_path: Path) -> None:
    import socket

    with socket.socket() as probe:  # a port with nothing listening
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    rig = _rig(tmp_path)
    _real_writer(rig, port)
    e = _start_error(rig)
    assert (e.code, e.retryable, e.not_sent) == ("cao_unreachable", True, True)


def test_other_reads_still_say_timeouts_are_retryable(tmp_path: Path) -> None:
    rig = _rig(tmp_path)
    rig.cao.mode = "slow"
    with pytest.raises(ShelfError) as exc:
        rig.actions.profiles()
    assert (exc.value.code, exc.value.retryable) == ("cao_timeout", True)
    assert exc.value.message == "CAO did not answer in time"


# --------------------------------------------------------------- CAO's provider-init timeouts
KIRO = "Kiro CLI initialization timed out waiting for the agent prompt (engine=v2, profile='analysis_supervisor')"


@pytest.mark.parametrize("status, prefix", [(400, ""), (500, "Failed to create session: ")])
def test_kiro_prompt_timeout_is_provider_not_ready(
    tmp_path: Path, status: int, prefix: str
) -> None:
    rig = _rig(tmp_path, {"provider_init_timeout": 60})
    _refuse(rig, status, prefix + KIRO)
    e = _start_error(rig)  # no provider chosen: CAO fell back to kiro_cli
    assert e.code == "cao_error"
    assert e.detail == {"cao_status": status, "reason": "provider_not_ready"}
    assert e.message == (
        "The kiro_cli CLI started but did not become ready within CAO's start limit. "
        "Raise CAO's provider_init_timeout (now 60 s), or choose another provider."
    )
    assert "analysis_supervisor" not in e.message and "v2" not in e.message


def test_kiro_prompt_timeout_without_health_value(tmp_path: Path) -> None:
    rig = _rig(tmp_path)
    _refuse(rig, 400, KIRO)
    e = _start_error(rig)
    assert e.detail["reason"] == "provider_not_ready"
    assert "(now" not in e.message
    assert e.message.endswith("Raise CAO's provider_init_timeout, or choose another provider.")


def test_kiro_prompt_timeout_profile_with_an_apostrophe(tmp_path: Path) -> None:
    rig = _rig(tmp_path)
    _refuse(
        rig,
        400,
        "Kiro CLI initialization timed out waiting for the agent prompt "
        '(engine=v3, profile="it\'s")',
    )
    assert _start_error(rig).detail["reason"] == "provider_not_ready"


@pytest.mark.parametrize(
    "detail, provider, follows",
    [
        ("Claude Code initialization timed out after 60s", "claude_code", True),
        ("Codex initialization timed out after 60s", "codex", True),
        ("Copilot initialization timed out after 60 seconds", "copilot_cli", False),
        ("Cursor CLI initialization timed out after 30 seconds", "cursor_cli", True),
        ("Grok CLI initialization timed out after 60s", "grok_cli", True),
        ("Hermes initialization timed out after 120 seconds", "hermes", False),
        ("Kimi CLI initialization timed out after 120.0 seconds", "kimi_cli", True),
        # Copilot and pr-review F3 on #2048: minimax_code.py, max(120, T) formatted with :g
        ("MiniMax Code initialization timed out after 120s", "mcode", True),
        ("MiniMax Code initialization timed out after 600s", "mcode", True),
        ("Antigravity CLI initialization timed out after 180.0 seconds", "antigravity_cli", True),
        ("Qwen Code initialization timed out after 180 seconds", "qwen_cli", True),
        ("OMP initialization timed out after 60s", "omp", True),
        ("Vibe initialization timed out after 60s", "vibe", True),
        ("mock_cli initialization timed out after 15 seconds", "mock_cli", False),
        (
            "OpenCode CLI initialization timed out after 120 seconds. OpenCode never replaced "
            "the shell. Pane tail: $ opencode --secret-flag | zsh: segfault",
            "opencode_cli",
            False,
        ),
    ],
)
def test_each_providers_init_timeout(
    tmp_path: Path, detail: str, provider: str, follows: bool
) -> None:
    rig = _rig(tmp_path, {"provider_init_timeout": 60})
    _refuse(rig, 500, "Failed to create session: " + detail)
    e = _start_error(rig)
    assert e.detail == {"cao_status": 500, "reason": "provider_not_ready"}
    assert e.message.startswith(f"The {provider} CLI started but did not become ready within ")
    if follows:
        assert "Raise CAO's provider_init_timeout (now 60 s)" in e.message
    else:
        assert "which CAO's provider_init_timeout does not change" in e.message
    assert "Pane tail" not in e.message and "secret" not in e.message


@pytest.mark.parametrize(
    "detail",
    [
        "Shell initialization timed out after 60s",  # kiro_cli.py:757, copilot_cli.py:448
        "Shell initialization timed out after 60.0s",  # vibe_cli.py:280 with a float
        "Shell initialization timed out after 10 seconds",  # antigravity_cli.py, qwen_cli.py
        "Failed to create session: Shell initialization timed out after 60s",
    ],
)
def test_shell_timeout_is_provider_not_ready(tmp_path: Path, detail: str) -> None:
    rig = _rig(tmp_path)
    _refuse(rig, 400, detail)
    e = _start_error(rig)
    assert e.detail["reason"] == "provider_not_ready"
    assert e.message == (
        "The terminal's shell did not become ready, so CAO did not start the CLI. Check that "
        "a new terminal opens a working shell, then start again."
    )


@pytest.mark.parametrize(
    "detail",
    [
        KIRO + " and more",  # anchored at the end
        "Note: " + KIRO,  # anchored at the start
        "Kiro CLI initialization timed out waiting for the agent prompt (engine=v2, profile=x)",
        "Codex startup prompt could not be dismissed within 60s: a trust or update dialog is "
        "still on screen",
        "Vibe MCP servers failed to register after 60s: one, two",
        "Claude Code initialization timed out after soon",
        "Shell initialization timed out after 60s; then more",
        "Unknown CLI initialization timed out after 60s",
    ],
)
def test_other_texts_are_not_provider_not_ready(tmp_path: Path, detail: str) -> None:
    rig = _rig(tmp_path)
    _refuse(rig, 400, detail)
    e = _start_error(rig)
    assert e.detail["reason"] == "unknown"


# ----------------------------------------------- pr-review F1 on #2048: a keyed replay's 424
def _replay_detail(cause: BaseException, retained: bool) -> str:
    """The 424 detail CAO sends for a keyed replay of a Start whose first try failed: the message
    its raise site builds (``terminal_service._failed_replay_error``)."""
    from unittest import mock

    from cli_agent_orchestrator.services import terminal_service

    found: Dict[str, Any] = (
        {"return_value": {"id": "ab12cd34"}} if retained else {"side_effect": ValueError("gone")}
    )
    with mock.patch.object(terminal_service, "get_terminal", **found):
        detail: str = terminal_service._failed_replay_error(
            "ab12cd34", "replay-key-0123456789", cause
        ).detail
    return detail


@pytest.mark.parametrize("retained", [False, True])
@pytest.mark.parametrize(
    "cause, reason",
    [
        (TimeoutError("Claude Code initialization timed out after 60s"), "provider_not_ready"),
        (TimeoutError(KIRO), "provider_not_ready"),
        (TimeoutError("Shell initialization timed out after 60s"), "provider_not_ready"),
        (ValueError("Unknown provider type: imaginary_cli"), "provider_invalid"),
    ],
)
def test_a_keyed_replay_of_a_failed_start_says_the_first_cause(
    tmp_path: Path, cause: BaseException, reason: str, retained: bool
) -> None:
    rig = _rig(tmp_path, {"provider_init_timeout": 60})
    detail = _replay_detail(cause, retained)
    assert detail.startswith("terminal 'ab12cd34' for idempotency_key 'replay-key-0123456789' ")
    assert ("retained" in detail) is retained
    _refuse(rig, 424, detail)
    e = _start_error(rig)
    assert e.code == "cao_error"
    assert e.detail == {"cao_status": 424, "reason": reason}
    assert "ab12cd34" not in e.message and "replay-key" not in e.message


def test_a_replay_of_an_unknown_cause_stays_unknown(tmp_path: Path) -> None:
    rig = _rig(tmp_path)
    _refuse(rig, 424, _replay_detail(RuntimeError("tmux went away"), retained=False))
    assert _start_error(rig).detail == {"cao_status": 424, "reason": "unknown"}


def test_a_replay_prefix_inside_another_detail_is_not_cut(tmp_path: Path) -> None:
    """Only CAO's prefix at the start is cut: a detail that holds it further on is read whole."""
    rig = _rig(tmp_path)
    _refuse(
        rig,
        400,
        "Working directory x: terminal 'ab12cd34' for idempotency_key 'replay-key-0123456789' "
        "failed to initialize: Unknown provider type: imaginary_cli",
    )
    assert _start_error(rig).detail["reason"] == "directory_missing"
