"""Why a Start failed comes from CAO; the Shelf only chooses the message (``start_error_reasons``).

CAO's ``POST /sessions`` answers a 400, 424 or 500 with its usual body (``detail`` only) and an
``X-CAO-Start-Reason`` header, with ``X-CAO-Start-Provider`` and
``X-CAO-Start-Init-Timeout-Follows-Setting`` where they apply (CAO's ``utils/start_failure.py``,
CAO releases after 2.8.0). Each answer here carries the headers CAO's own ``start_failure_of``
gives for the exception thrown (CAO's api/main.py sends them;
test/api/test_create_session_start_reasons.py checks that), so a change to CAO's reasons shows
here. CAO's body is never read: an older CAO, which sends no header, gets the generic message.
"""

from __future__ import annotations

import dataclasses
import io
import urllib.error
import urllib.parse
from pathlib import Path
from typing import Any, Callable, Dict, Optional
from unittest import mock

import pytest
from cao_shelf.errors import ShelfError
from cao_shelf.options import HostOptions
from cao_shelf_support import HERMES_OPTIONS, ActionsRig, WithHeaders

GENERIC = (
    "CAO refused to start the session. Check that the name is not already used, the "
    "working directory exists and the profile is installed."
)


# a CAO after 2.8.0: /health says its allowance, so a Start reads the profile's own from
# GET /agents/profiles/{name}/start-allowance, which says the profile's provider_init_timeout (60)
WITH_ALLOWANCE = {"provider_init_timeout": 60, "start_allowance_seconds": 430}


def _rig(
    tmp_path: Path, health: Optional[Dict[str, Any]] = None, options: HostOptions = HERMES_OPTIONS
) -> ActionsRig:
    r = ActionsRig(tmp_path, "busy", options=options)
    r.cao.health_extra = dict(health or {})
    return r.warm()


def _answer(rig: ActionsRig, status: int, answer: Any) -> None:
    real = rig.cao._route

    def route(method: str, path: str, query: Dict[str, str], req_body: Any) -> Any:
        if method == "POST" and path == "/sessions":
            return status, answer
        return real(method, path, query, req_body)

    rig.cao._route = route  # type: ignore[method-assign]


def _headers(**headers: str) -> WithHeaders:
    """A CAO error body (``detail`` only, as CAO sends) with these ``X-CAO-Start-*`` headers."""
    names = {
        "reason": "X-CAO-Start-Reason",
        "provider": "X-CAO-Start-Provider",
        "follows": "X-CAO-Start-Init-Timeout-Follows-Setting",
        "seconds": "X-CAO-Start-Init-Timeout-Seconds",
        "setting": "X-CAO-Start-Init-Timeout-Setting",
    }
    return WithHeaders({"detail": "x"}, {names[k]: v for k, v in headers.items()})


def _cao_answer(status: int, exc: BaseException) -> WithHeaders:
    """What CAO's ``POST /sessions`` sends for ``exc`` (api/main.py ``create_session``): the
    ``HTTPException`` body and the start failure's headers."""
    from cli_agent_orchestrator.utils.start_failure import start_failure_of

    detail = str(exc) if status == 400 else f"Failed to create session: {exc}"
    return WithHeaders({"detail": detail}, start_failure_of(exc).as_headers())


def _replay_answer(cause: BaseException, retained: bool) -> WithHeaders:
    """The 424 CAO sends for a keyed replay of a Start whose first try raised ``cause``."""
    from cli_agent_orchestrator.services import terminal_service
    from cli_agent_orchestrator.utils.start_failure import start_failure_of

    found: Dict[str, Any] = (
        {"return_value": {"id": "ab12cd34"}} if retained else {"side_effect": ValueError("gone")}
    )
    with mock.patch.object(terminal_service, "get_terminal", **found):
        failed = terminal_service._failed_replay_error("ab12cd34", "replay-key-0123", cause)
    # api/main.py ``_idempotent_create_failed_response``
    return WithHeaders(
        {"detail": failed.detail, "terminal_id": failed.terminal_id},
        start_failure_of(failed).as_headers(),
    )


def _start(rig: ActionsRig, provider: Optional[str] = None, key: int = 7) -> ShelfError:
    body: Dict[str, Any] = {
        "idempotency_key": f"{key:032x}",
        "agent_profile": "analysis_supervisor",
        "working_directory": "/work/secret-project",
        "name": "secret-name",
    }
    if provider:
        body["provider"] = provider
    with pytest.raises(ShelfError) as exc:
        rig.actions.start(body)
    return exc.value


def _raised(fn: Callable[..., Any], *args: Any, **kwargs: Any) -> BaseException:
    with pytest.raises(Exception) as exc:
        fn(*args, **kwargs)
    return exc.value


# ----------------------------------------------------------------- each exception CAO raises
def _name_taken() -> BaseException:  # services/terminal_service.py create_terminal
    return _declared("name_taken", "Session 'cao-secret-name' already exists")


def _declared(reason: str, text: str, **facts: Any) -> BaseException:
    """An exception declaring ``reason`` as CAO's raise sites do (``declare``)."""
    from cli_agent_orchestrator.utils.start_failure import StartFailure, StartReason, declare

    return declare(ValueError(text), StartFailure(StartReason(reason), **facts))


def _no_home() -> BaseException:  # utils/paths.py WorkingDirectoryError
    return _declared(
        "directory_missing", "Cannot expand '~x/secret-project': no home directory for that user"
    )


def _unknown_provider() -> BaseException:  # providers/manager.py
    return _declared("provider_invalid", "Unknown provider type: imaginary_cli")


def _kiro_not_found(agent: str = "analysis_supervisor") -> BaseException:
    from cli_agent_orchestrator.providers.kiro_identity import require_kiro_agent_defined

    return _raised(require_kiro_agent_defined, agent, [])


def _kiro_fallback() -> BaseException:
    from cli_agent_orchestrator.providers.kiro_identity import KIRO_FALLBACK_AGENTS

    return _kiro_not_found(sorted(KIRO_FALLBACK_AGENTS)[0])


def _kiro_header(observed: list) -> BaseException:  # type: ignore[type-arg]
    from cli_agent_orchestrator.providers.kiro_identity import require_header_identity

    return _raised(require_header_identity, "analysis_supervisor", observed)


NOT_LOADED = (
    "kiro-cli did not load the agent profile (it may need upgrading, have an invalid config, or "
    "be in plan mode)."
)


def _kiro_plan_mode() -> BaseException:
    from cli_agent_orchestrator.providers.kiro_identity import (
        PLAN_MODE_AGENT,
        require_header_identity,
    )

    return _raised(
        require_header_identity, "analysis_supervisor", [PLAN_MODE_AGENT], plan_mode=True
    )


def _kiro_notice(cause: str) -> BaseException:
    """kiro-cli's fallback notice for the agent, with this cause, under the agent's own header."""
    from cli_agent_orchestrator.providers.kiro_identity import require_header_identity

    return _raised(
        require_header_identity,
        "analysis_supervisor",
        ["analysis_supervisor"],
        fallback="default",
        fallback_cause=cause,
    )


def _kiro_cli_missing() -> BaseException:  # providers/kiro_capabilities.py KiroCapabilityError
    return _declared(
        "provider_failed", "Kiro engine 'v2' cannot start: kiro-cli missing.", provider="kiro_cli"
    )


def _not_ready(
    provider: str, follows: bool, seconds: Optional[int] = 60, setting: Optional[str] = "server"
) -> BaseException:
    """A provider's readiness timeout as its raise site declares it: ``seconds`` is the
    ``provider_init_timeout`` its wait read, ``setting`` where from (``server``/``profile``)."""
    from cli_agent_orchestrator.utils.start_failure import provider_not_ready_error

    return provider_not_ready_error(
        "X initialization timed out after 60s. Pane tail: $ cli --secret-flag",
        provider=provider,
        follows_init_timeout=follows,
        init_timeout=seconds,
        init_timeout_setting=setting,  # type: ignore[arg-type]
    )


def _shell() -> BaseException:
    from cli_agent_orchestrator.utils.start_failure import shell_not_ready_error

    return shell_not_ready_error("Shell initialization timed out after 60s", provider="codex")


CASES = [
    pytest.param(_name_taken, 400, "name_taken", "A session with that name already exists.",
                 id="name_taken"),
    pytest.param(_no_home, 400, "directory_missing",
                 "The working directory does not exist or is not allowed.", id="directory"),
    pytest.param(_unknown_provider, 400, "provider_invalid",
                 "The chosen provider is not available in this CAO version.", id="provider"),
    pytest.param(_kiro_not_found, 400, "profile_missing",
                 "The agent profile is not installed for the provider.", id="kiro_not_found"),
    pytest.param(lambda: _kiro_header(["kiro_default"]), 400, "profile_missing",
                 "The agent profile is not installed for the provider.", id="kiro_wrong_agent"),
    # pr-review F5 on 24d821ff: an agent kiro-cli has and did not load is not "not installed"
    pytest.param(lambda: _kiro_header(["analysis_supervisor", "kiro_default"]), 400,
                 "profile_not_loaded", NOT_LOADED, id="kiro_two_headers"),
    pytest.param(_kiro_plan_mode, 400, "profile_not_loaded", NOT_LOADED, id="kiro_plan_mode"),
    pytest.param(lambda: _kiro_notice("needs upgrading for this agent engine"), 400,
                 "profile_not_loaded", NOT_LOADED, id="kiro_needs_upgrading"),
    pytest.param(lambda: _kiro_notice("has an invalid config"), 400, "profile_not_loaded",
                 NOT_LOADED, id="kiro_invalid_config"),
    pytest.param(lambda: _kiro_notice("not found"), 400, "profile_missing",
                 "The agent profile is not installed for the provider.", id="kiro_notice_missing"),
    pytest.param(_kiro_fallback, 400, "profile_refused",
                 "That profile is a Kiro fallback agent, which CAO does not launch. Choose a CAO "
                 "profile that is not a Kiro fallback agent.", id="kiro_fallback"),
    pytest.param(lambda: _kiro_header([]), 400, "identity_unconfirmed",
                 "The CLI started, but CAO could not confirm which agent is running. Check the "
                 "agent profile, the kiro-cli version and the pane width, then retry.",
                 id="kiro_header"),
    pytest.param(_kiro_cli_missing, 400, "provider_failed",
                 "The kiro_cli CLI did not start. Check that the CLI is installed and working.",
                 id="kiro_cli_missing"),
    pytest.param(lambda: _not_ready("codex", True), 500, "provider_not_ready",
                 "The codex CLI started but did not become ready within CAO's start limit. "
                 "Raise CAO's provider_init_timeout (now 60 s), or choose another provider.",
                 id="not_ready_follows"),
    pytest.param(lambda: _not_ready("copilot_cli", False), 500, "provider_not_ready",
                 "The copilot_cli CLI started but did not become ready within its own start "
                 "limit, which CAO's provider_init_timeout does not change. Check that the CLI "
                 "works, or choose another provider.", id="not_ready_fixed"),
    pytest.param(_shell, 500, "provider_not_ready",
                 "The terminal's shell did not become ready, so CAO did not start the CLI. Check "
                 "that a new terminal opens a working shell, then start again.", id="shell"),
    pytest.param(lambda: RuntimeError("tmux went away"), 500, "unknown", GENERIC, id="unknown"),
]  # fmt: skip


@pytest.mark.parametrize("make, status, reason, message", CASES)
def test_cao_says_the_reason_the_shelf_says_its_message(
    tmp_path: Path, make: Callable[[], BaseException], status: int, reason: str, message: str
) -> None:
    rig = _rig(tmp_path, WITH_ALLOWANCE)
    _answer(rig, status, _cao_answer(status, make()))
    e = _start(rig)
    assert e.code == "cao_error"
    assert e.detail == {"cao_status": status, "reason": reason}
    assert e.message == message
    for secret in ("secret", "analysis_supervisor", "imaginary_cli", "Pane tail"):
        assert secret not in e.message  # CAO's text, and the request's values, are never echoed


@pytest.mark.parametrize("retained", [False, True], ids=["row gone", "row retained"])
@pytest.mark.parametrize("make, status, reason, message", CASES)
def test_a_keyed_replay_says_the_first_tries_reason(
    tmp_path: Path,
    make: Callable[[], BaseException],
    status: int,
    reason: str,
    message: str,
    retained: bool,
) -> None:
    rig = _rig(tmp_path, WITH_ALLOWANCE)
    answer = _replay_answer(make(), retained)
    assert ("retained" in answer.payload["detail"]) is retained
    _answer(rig, 424, answer)
    e = _start(rig)
    assert e.detail == {"cao_status": 424, "reason": reason}
    assert e.message == message


def test_a_failure_without_the_number_names_none(tmp_path: Path) -> None:
    """No ``X-CAO-Start-Init-Timeout-Seconds`` (a raise site that does not say it): no number,
    and never one from anywhere else (/health's or the start-allowance lookup's)."""
    rig = _rig(tmp_path, WITH_ALLOWANCE)
    _answer(rig, 500, _cao_answer(500, _not_ready("kiro_cli", True, seconds=None, setting=None)))
    e = _start(rig)
    assert "(now" not in e.message
    assert e.message.endswith("Raise CAO's provider_init_timeout, or choose another provider.")


def test_a_wait_that_read_the_profiles_override_names_the_profiles(tmp_path: Path) -> None:
    """pr-review F2 on 24d821ff: a profile with its own ``provider_init_timeout`` (300 s) waits
    that, whatever the server's (60 s): CAO's failure says the 300 and that it is the profile's."""
    rig = _rig(tmp_path, WITH_ALLOWANCE)
    rig.cao.start_allowances["analysis_supervisor"] = 1260
    rig.cao.profile_init_timeouts["analysis_supervisor"] = 300
    _answer(rig, 500, _cao_answer(500, _not_ready("codex", True, 300, "profile")))
    e = _start(rig)
    assert e.message == (
        "The codex CLI started but did not become ready within CAO's start limit. Raise the "
        "profile's provider_init_timeout (now 300 s), or choose another provider."
    )


def test_a_provider_that_reads_only_the_servers_value_names_caos(tmp_path: Path) -> None:
    """pr-review F4 on c2aa71df: kiro_cli reads only the server's provider_init_timeout, so a
    profile's 300 s override did not set its 60 s wait. CAO's start-allowance lookup says 300
    (max of the two); the message names CAO's 60, from the failure, never the lookup's 300."""
    rig = _rig(tmp_path, WITH_ALLOWANCE)
    rig.cao.start_allowances["analysis_supervisor"] = 1260
    rig.cao.profile_init_timeouts["analysis_supervisor"] = 300
    rig.actions.profile_start_timeout("analysis_supervisor", f"{7:032x}")
    _answer(rig, 500, _cao_answer(500, _not_ready("kiro_cli", True, 60, "server")))
    e = _start(rig)
    assert e.message.endswith(
        "Raise CAO's provider_init_timeout (now 60 s), or choose another provider."
    )
    assert "300" not in e.message and "profile's" not in e.message


def test_a_floor_wait_below_its_floor_names_no_setting(tmp_path: Path) -> None:
    """pr-review F5 on c2aa71df: MiniMax at CAO's default 60 s waited its 120 s floor, so CAO says
    the wait does not follow the setting, and the message does not send the user to it."""
    from cli_agent_orchestrator.utils.start_failure import provider_not_ready_error

    rig = _rig(tmp_path, WITH_ALLOWANCE)
    # minimax_code.py: follows_init_timeout=init_timeout >= READY_TIMEOUT_FLOOR_S (60 >= 120)
    floor = provider_not_ready_error(
        "x", provider="mcode", follows_init_timeout=False, init_timeout=60,
        init_timeout_setting="server",
    )  # fmt: skip
    _answer(rig, 500, _cao_answer(500, floor))
    e = _start(rig)
    assert "Raise" not in e.message and "(now" not in e.message
    assert "its own start limit" in e.message


@pytest.mark.parametrize("said", ["0", "-5", "300s", "86401", "1e3", " 60"])
def test_a_number_that_is_not_believable_names_none(tmp_path: Path, said: str) -> None:
    rig = _rig(tmp_path, WITH_ALLOWANCE)
    _answer(rig, 500, _headers(
        reason="provider_not_ready", provider="codex", follows="true", seconds=said,
        setting="profile",
    ))  # fmt: skip
    e = _start(rig)
    assert "(now" not in e.message
    assert e.message.endswith(
        "Raise the profile's provider_init_timeout, or choose another provider."
    )


def test_a_setting_this_app_does_not_know_is_caos(tmp_path: Path) -> None:
    rig = _rig(tmp_path, WITH_ALLOWANCE)
    _answer(rig, 500, _headers(
        reason="provider_not_ready", provider="codex", follows="true", seconds="90",
        setting="elsewhere",
    ))  # fmt: skip
    assert _start(rig).message.endswith(
        "Raise CAO's provider_init_timeout (now 90 s), or choose another provider."
    )


@pytest.mark.parametrize(
    "said, chosen, named",
    [
        ("claude_code", "kiro_cli", "claude_code"),  # CAO's own provider wins
        (None, "codex", "codex"),  # CAO said none: the chosen provider
        ("some_new_cli", None, None),  # not a provider this app knows: not named
        (None, "custom_cli", None),
    ],
)
def test_the_provider_a_message_names(
    tmp_path: Path, said: Optional[str], chosen: Optional[str], named: Optional[str]
) -> None:
    rig = _rig(tmp_path)
    _answer(rig, 400, _headers(reason="provider_failed", **({"provider": said} if said else {})))
    e = _start(rig, chosen)
    assert e.detail["reason"] == "provider_failed"
    if named:
        assert e.message.startswith(f"The {named} CLI did not start.")
    else:
        assert e.message.startswith("The agent CLI did not start.")
        assert "some_new_cli" not in e.message and "custom_cli" not in e.message


def test_a_not_ready_without_the_setting_fact_names_no_remedy(tmp_path: Path) -> None:
    rig = _rig(tmp_path, WITH_ALLOWANCE)
    _answer(rig, 500, _headers(reason="provider_not_ready", provider="omp", follows="yes"))
    e = _start(rig)
    assert e.detail["reason"] == "provider_not_ready"
    assert e.message == (
        "The omp CLI started but did not become ready in time. Check that the CLI works, or "
        "choose another provider."
    )


@pytest.mark.parametrize(
    "answer",
    [
        pytest.param({"detail": "Session 'cao-x' already exists"}, id="older CAO, no header"),
        pytest.param(_headers(reason="a_reason_added_later"), id="a code not known"),
        pytest.param(_headers(reason="Name_Taken"), id="not a code"),
        pytest.param(_headers(reason="name taken\tx"), id="not a word"),
        pytest.param({"detail": "x", "reason": "name_taken"}, id="in the body, not a header"),
        pytest.param({"detail": {"reason": "name_taken"}}, id="inside detail"),
    ],
)
def test_an_answer_that_says_no_known_reason_is_unknown(tmp_path: Path, answer: Any) -> None:
    """An older CAO (2.8.0 or earlier) sends no header: its body is never read."""
    rig = _rig(tmp_path)
    _answer(rig, 400, answer)
    e = _start(rig)
    assert e.detail == {"cao_status": 400, "reason": "unknown"}
    assert e.message == GENERIC


def test_a_non_json_body_is_unknown(tmp_path: Path) -> None:
    rig = _rig(tmp_path)
    real_open = rig.opener.open

    def raw_open(req: Any, timeout: Any = None) -> Any:
        if req.get_method() == "POST" and urllib.parse.urlsplit(req.full_url).path == "/sessions":
            page = io.BytesIO(b"<html>Bad Gateway</html>")
            raise urllib.error.HTTPError(req.full_url, 502, "err", {}, page)  # type: ignore[arg-type]
        return real_open(req, timeout=timeout)

    rig.opener.open = raw_open  # type: ignore[method-assign]
    assert _start(rig).detail == {"cao_status": 502, "reason": "unknown"}


def test_the_kiro_crew_host_keeps_one_message(tmp_path: Path) -> None:
    """``start_error_reasons`` off (Kiro Crew, the defaults): CAO's reason is not read."""
    options = dataclasses.replace(HERMES_OPTIONS, start_error_reasons=False)
    rig = _rig(tmp_path, options=options)
    _answer(rig, 400, _cao_answer(400, _name_taken()))
    e = _start(rig)
    assert e.detail == {"cao_status": 400}
    assert e.message == GENERIC


def test_every_reason_cao_can_say_has_its_message() -> None:
    """A code CAO adds must be given a message here (or it reads as ``unknown``)."""
    from cao_shelf.actions import _start_error
    from cao_shelf.cao import extract_cao_start_failure

    from cli_agent_orchestrator.utils.start_failure import StartFailure, StartReason

    for reason in StartReason:
        headers = StartFailure(reason, provider="codex").as_headers()
        said, message = _start_error(extract_cao_start_failure(headers), None)
        if reason is StartReason.UNKNOWN:
            assert (said, message) == ("unknown", GENERIC)
        else:
            assert said != "unknown" and message != GENERIC, reason


def test_the_header_names_are_caos() -> None:
    """The Shelf reads the names CAO sends (``utils/start_failure.py``)."""
    from cao_shelf import cao

    from cli_agent_orchestrator.utils import start_failure

    assert cao.START_REASON_HEADER == start_failure.START_REASON_HEADER
    assert cao.START_PROVIDER_HEADER == start_failure.START_PROVIDER_HEADER
    assert (
        cao.START_INIT_TIMEOUT_FOLLOWS_SETTING_HEADER
        == start_failure.START_INIT_TIMEOUT_FOLLOWS_SETTING_HEADER
    )
    assert cao.START_INIT_TIMEOUT_SECONDS_HEADER == start_failure.START_INIT_TIMEOUT_SECONDS_HEADER
    assert cao.START_INIT_TIMEOUT_SETTING_HEADER == start_failure.START_INIT_TIMEOUT_SETTING_HEADER


def test_the_header_names_are_read_in_any_case(tmp_path: Path) -> None:
    """HTTP header names are case-insensitive: a proxy may lower-case them."""
    rig = _rig(tmp_path, WITH_ALLOWANCE)
    _answer(rig, 500, WithHeaders({"detail": "x"}, {
        "x-cao-start-reason": "provider_not_ready",
        "x-cao-start-provider": "codex",
        "x-cao-start-init-timeout-follows-setting": "true",
        "x-cao-start-init-timeout-seconds": "60",
        "x-cao-start-init-timeout-setting": "server",
    }))  # fmt: skip
    e = _start(rig)
    assert e.detail == {"cao_status": 500, "reason": "provider_not_ready"}
    assert "Raise CAO's provider_init_timeout (now 60 s)" in e.message


def test_the_headers_are_read_from_a_real_http_answer() -> None:
    """Over a socket (``serve_fake_cao``), urllib's own ``HTTPError.headers`` carry the reason."""
    from cao_shelf.actions import CaoWriter
    from cao_shelf_support import FakeCao, serve_fake_cao

    cao = FakeCao("busy")
    real = cao._route
    answer = _cao_answer(500, _not_ready("codex", False))

    def route(method: str, path: str, query: Dict[str, str], req_body: Any) -> Any:
        if method == "POST" and path == "/sessions":
            return 500, answer
        return real(method, path, query, req_body)

    cao._route = route  # type: ignore[method-assign]
    served = serve_fake_cao(cao)
    try:
        client = CaoWriter(f"http://127.0.0.1:{served.port}")
        with pytest.raises(ShelfError) as exc:
            client._request("POST", "/sessions", {"agent_profile": "x"})
    finally:
        served.close()
    assert exc.value.detail == {"cao_status": 500}
    assert getattr(exc.value, "_cao_start_failure") == {
        "reason": "provider_not_ready",
        "provider": "codex",
        "init_timeout_follows_setting": False,
    }
