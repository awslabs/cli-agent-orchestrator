"""HostOptions: what a host that leaves every option off (Kiro Crew) gets, and the options the
Hermes host turns on that the other suites do not cover.

The defaults are the behaviour shelf-core had before the options existed: a Start waits 30 s and
a timeout is the plain retryable ``cao_timeout``, ``/profiles`` has no ``start_timeout_seconds``,
a refused Start has one fixed message and ``detail.cao_status`` only, a prompt is read with
``mode=full`` and only the ``mock_cli`` approval gets quick answers, a connect timeout is a
``cao_timeout``, and the first revision is 1.
"""

from __future__ import annotations

import contextlib
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import cao_shelf_support as sup
import pytest
from cao_shelf.actions import START_READ_TIMEOUT
from cao_shelf.cao import CaoClient
from cao_shelf.config import DEFAULTS
from cao_shelf.errors import ShelfError
from cao_shelf.ledger import Ledger
from cao_shelf.options import HostOptions
from cao_shelf.poller import Poller, restart_revision_base
from cao_shelf_support import HERMES_OPTIONS, ActionsRig, validate

WAITING = "b94da5c6"  # the tester in payments-fix, waiting_user_answer on the busy day
GENERIC = (
    "CAO refused to start the session. Check that the name is not already used, the working "
    "directory exists and the profile is installed."
)
KIRO_TIMEOUT = (
    "Kiro CLI initialization timed out waiting for the agent prompt "
    "(engine=v2, profile='developer')"
)
MENU = (sup.FIXTURES / "screens" / "claude_code_menu.txt").read_text()


def _rig(tmp_path: Path, options: HostOptions = HostOptions(), **health: Any) -> ActionsRig:
    r = ActionsRig(tmp_path, "busy", options=options)
    r.cao.health_extra = dict(health)
    return r.warm()


def _body(key: int = 7, profile: str = "developer") -> Dict[str, Any]:
    return {
        "idempotency_key": f"{key:032x}",
        "agent_profile": profile,
        "working_directory": "/work/project",
    }


def _spy(rig: ActionsRig) -> List[Tuple[str, str, Optional[float]]]:
    seen: List[Tuple[str, str, Optional[float]]] = []
    real = rig.opener.open

    def spy(req: Any, timeout: Optional[float] = None) -> Any:
        seen.append((req.get_method(), req.full_url, timeout))
        return real(req, timeout=timeout)

    rig.opener.open = spy  # type: ignore[method-assign]
    return seen


def _refuse(rig: ActionsRig, status: int, detail: str) -> None:
    real = rig.cao._route

    def route(method: str, path: str, query: Dict[str, str], body: Any) -> Any:
        if method == "POST" and path == "/sessions":
            return status, {"detail": detail}
        return real(method, path, query, body)

    rig.cao._route = route  # type: ignore[method-assign]


def _start_error(rig: ActionsRig) -> ShelfError:
    with pytest.raises(ShelfError) as exc:
        rig.actions.start(_body())
    return exc.value


def test_the_defaults_are_off_and_hermes_turns_each_on() -> None:
    ours = (
        "connect_timeout_not_sent",
        "start_wait_from_cao",
        "start_error_reasons",
        "screen_prompts",
        "start_jobs",
    )
    assert not any(getattr(HostOptions(), name) for name in ours)
    assert all(getattr(HERMES_OPTIONS, name) for name in ours)


# ----------------------------------------------------------------------------- Kiro Crew: Start
def test_default_start_waits_30_s_and_reads_no_profile(tmp_path: Path) -> None:
    """Kiro Crew never asks CAO for a start allowance, even from a CAO that reports one."""
    rig = _rig(tmp_path, provider_init_timeout=600, start_allowance_seconds=2460)
    rig.cao.profile_details["developer"] = {"provider_init_timeout": 900}
    rig.cao.start_allowances["developer"] = 3660
    seen = _spy(rig)
    rig.actions.start(_body())
    assert [t for m, url, t in seen if m == "POST"] == [START_READ_TIMEOUT] == [30.0]
    assert not [url for m, url, _ in seen if "/agents/profiles" in url]


def test_default_start_timeout_is_the_plain_retryable_cao_timeout(tmp_path: Path) -> None:
    rig = _rig(tmp_path)
    rig.cao.mode = "slow"
    e = _start_error(rig)
    assert (e.code, e.http_status, e.retryable) == ("cao_timeout", 504, True)
    assert e.message == "CAO did not answer in time"
    assert e.detail is None
    validate("errors.schema.json", e.envelope())


def test_default_profiles_reply_has_no_start_wait(tmp_path: Path) -> None:
    rig = _rig(tmp_path, provider_init_timeout=120)
    first = rig.actions.profiles()
    assert set(first) == {"profiles"}
    assert set(rig.actions.profiles()) == {"profiles"}  # the cached reply too
    validate("actions.schema.json", first, "Profiles")


@pytest.mark.parametrize(
    "status, detail",
    [
        (409, "Session 'cao-x' already exists"),
        (400, "Working directory does not exist: '/nope'"),
        (500, "Failed to create session: " + KIRO_TIMEOUT),
        (500, "Failed to create session: MiniMax Code initialization timed out after 120s"),
        (400, "something CAO has never said"),
    ],
)
def test_default_start_error_is_one_fixed_message_and_the_status(
    tmp_path: Path, status: int, detail: str
) -> None:
    rig = _rig(tmp_path, provider_init_timeout=60)
    _refuse(rig, status, detail)
    e = _start_error(rig)
    assert (e.code, e.message, e.detail) == ("cao_error", GENERIC, {"cao_status": status})
    validate("errors.schema.json", e.envelope())


# ---------------------------------------------------------------------------- Kiro Crew: prompt
def test_default_prompt_reads_full_output_only(tmp_path: Path) -> None:
    rig = _rig(tmp_path)
    rig.cao.outputs[WAITING] = "line one\n\x1b[1mAPPROVAL_REQUIRED: push to origin?\x1b[0m\n"
    got = rig.actions.prompt(WAITING)
    assert got["tail"] == ["line one", "APPROVAL_REQUIRED: push to origin?"]
    assert got["suggested"] == [{"label": "Approve", "send": "y"}, {"label": "Deny", "send": "n"}]
    assert rig.cao.reads_in_mode(WAITING, "screen") == 0
    assert rig.cao.reads_in_mode(WAITING, "full") == 1
    # the answer's re-read is the same full read, so the token matches
    out = rig.actions.answer(
        WAITING,
        {
            "answer": "y",
            "expect_status": "waiting_user_answer",
            "prompt_token": got["prompt_token"],
        },
    )
    assert out["delivered"] is True
    assert rig.cao.reads_in_mode(WAITING, "screen") == 0


def test_default_claude_code_menu_gets_no_quick_answers(tmp_path: Path) -> None:
    """Copilot on #2048: numbered-menu buttons would hide Kiro Crew's typed answer."""
    rig = _rig(tmp_path)
    rig.cao.terminals[WAITING]["provider"] = "claude_code"
    rig.cao.outputs[WAITING] = MENU
    rig.cao.screen_outputs[WAITING] = MENU
    got = rig.actions.prompt(WAITING)
    assert got["suggested"] == []
    assert got["prompt_token"]  # answerable with the typed answer
    assert rig.cao.reads_in_mode(WAITING, "screen") == 0
    hermes = _rig(tmp_path / "h", HERMES_OPTIONS)
    hermes.cao.terminals[WAITING]["provider"] = "claude_code"
    hermes.cao.screen_outputs[WAITING] = MENU
    assert [s["send"] for s in hermes.actions.prompt(WAITING)["suggested"]] == ["1", "2"]


# ------------------------------------------------------------------- Kiro Crew: connect timeout
def _connect_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    import cao_shelf.cao as cao_mod

    def no_connection(*args: Any, **kwargs: Any) -> Any:
        raise TimeoutError("timed out")

    monkeypatch.setattr(cao_mod.socket, "create_connection", no_connection)


@pytest.mark.parametrize(
    "not_sent, code, status, message",
    [
        (False, "cao_timeout", 504, "CAO did not answer in time"),
        (True, "cao_unreachable", 502, "CAO is not reachable"),
    ],
)
def test_connect_timeout_by_host_option(
    monkeypatch: pytest.MonkeyPatch, not_sent: bool, code: str, status: int, message: str
) -> None:
    _connect_timeout(monkeypatch)
    client = CaoClient("http://127.0.0.1:9", connect_timeout_not_sent=not_sent)
    with pytest.raises(ShelfError) as exc:
        client.health()
    e = exc.value
    assert (e.code, e.http_status, e.message, e.not_sent) == (code, status, message, not_sent)


# ------------------------------------------------------ Hermes: CAO's own allowance for the profile
ALLOWANCE_URL = "http://127.0.0.1:9889/agents/profiles/developer/start-allowance"


def test_start_waits_caos_allowance_for_the_profile(tmp_path: Path) -> None:
    """J2 (pr-review on #2048): CAO owns the bound. The Start waits CAO's
    ``start_allowance_seconds`` for the profile (which already covers the profile's own
    provider_init_timeout) plus the Shelf's 15 s, and copies no part of the formula."""
    rig = _rig(tmp_path, HERMES_OPTIONS, provider_init_timeout=60, start_allowance_seconds=430)
    rig.cao.start_allowances["developer"] = 1260
    seen = _spy(rig)
    rig.actions.start(_body())
    assert [(url, t) for m, url, t in seen if "/start-allowance" in url] == [(ALLOWANCE_URL, 5.0)]
    assert [t for m, _, t in seen if m == "POST"] == [1275.0]
    assert rig.actions.profile_start_timeout("developer") == {"start_timeout_seconds": 1275}
    assert rig.actions.profiles()["start_timeout_seconds"] == 445  # /health's, for no profile


def test_an_older_cao_gets_the_fixed_fallback_and_no_allowance_read(tmp_path: Path) -> None:
    """A CAO whose /health has no start_allowance_seconds (2.8.0 or earlier) has no per-profile
    route either: the fixed FALLBACK_START_ALLOWANCE (430) plus 15 s, without asking."""
    from cao_shelf.actions import FALLBACK_START_ALLOWANCE

    rig = _rig(tmp_path, HERMES_OPTIONS, provider_init_timeout=600)
    seen = _spy(rig)
    rig.actions.start(_body())
    assert not [url for _, url, _ in seen if "/agents/profiles" in url]
    assert [t for m, _, t in seen if m == "POST"] == [445.0] == [FALLBACK_START_ALLOWANCE + 15.0]
    assert rig.actions.profile_start_timeout("developer") == {"start_timeout_seconds": 445}
    assert rig.actions.profiles()["start_timeout_seconds"] == 445


def _health_refused(tmp_path: Path, **health: Any) -> ActionsRig:
    """A CAO whose every /health read so far answered HTTP 500 (the poller still reads it)."""
    r = ActionsRig(tmp_path, "busy", options=HERMES_OPTIONS)
    r.cao.health_extra = dict(health)
    real = r.cao._route

    def route(method: str, path: str, query: Dict[str, str], body: Any) -> Any:
        if method == "GET" and path == "/health":
            return 500, {"detail": "boom"}
        return real(method, path, query, body)

    r.cao._route = route  # type: ignore[method-assign]
    return r.warm()


def test_a_refused_health_read_does_not_make_a_current_cao_old(tmp_path: Path) -> None:
    """Copilot 5097499237: /health answered 500, so its allowance is not known, but the CAO is
    current. The Start reads the profile's own allowance (1260 + 15), not the 445 s fallback."""
    rig = _health_refused(tmp_path, start_allowance_seconds=430)
    assert rig.poller.start_allowance() is None
    assert rig.poller.health_lacks_start_allowance() is False
    rig.cao.start_allowances["developer"] = 1260
    seen = _spy(rig)
    rig.actions.start(_body())
    assert [url for _, url, _ in seen if "/start-allowance" in url] == [ALLOWANCE_URL]
    assert [t for m, _, t in seen if m == "POST"] == [1275.0]


def test_a_refused_health_read_of_an_older_cao_gets_the_fallback(tmp_path: Path) -> None:
    """The same, on a CAO without the per-profile route (its 404): the fixed fallback."""
    from cao_shelf.actions import FALLBACK_START_ALLOWANCE

    rig = _health_refused(tmp_path)
    seen = _spy(rig)
    rig.actions.start(_body())
    assert [url for _, url, _ in seen if "/start-allowance" in url] == [ALLOWANCE_URL]
    assert [t for m, _, t in seen if m == "POST"] == [FALLBACK_START_ALLOWANCE + 15.0]


def test_a_404_from_a_cao_that_said_its_allowance_is_an_error(tmp_path: Path) -> None:
    """A CAO whose /health said its allowance has the route: a 404 there is not "older"."""
    rig = _rig(tmp_path, HERMES_OPTIONS, start_allowance_seconds=430)
    real = rig.cao._route

    def route(method: str, path: str, query: Dict[str, str], body: Any) -> Any:
        if path.endswith("/start-allowance"):
            return 404, {"detail": "Not Found"}
        return real(method, path, query, body)

    rig.cao._route = route  # type: ignore[method-assign]
    with pytest.raises(ShelfError) as exc:
        rig.actions.start(_body())
    assert exc.value.code == "not_found"
    assert rig.cao.count("POST", "/sessions") == 0


@pytest.mark.parametrize("raw", [True, "430", 0, -5, 430.5, 5 * 86400 + 1, None, [430]])
def test_a_bad_allowance_is_not_believed(tmp_path: Path, raw: Any) -> None:
    rig = _rig(tmp_path, HERMES_OPTIONS, start_allowance_seconds=raw)
    assert rig.poller.start_allowance() is None
    assert rig.actions.start_timeout() == 445
    good = _rig(tmp_path / "good", HERMES_OPTIONS, start_allowance_seconds=430)
    good.cao.start_allowances["developer"] = raw
    with pytest.raises(ShelfError) as exc:
        good.actions.profile_start_timeout("developer")
    assert exc.value.code == "cao_incompatible"


def test_a_start_wait_that_cannot_be_read_is_an_error_and_the_start_is_not_sent(
    tmp_path: Path,
) -> None:
    """Copilot on #2048: never the server-wide wait for a profile whose own could not be read.
    The lookup raises, and a Start that has to read it raises before POST /sessions."""
    rig = _rig(tmp_path, HERMES_OPTIONS, start_allowance_seconds=430)
    rig.cao.unloadable_profiles.add("developer")
    with pytest.raises(ShelfError) as exc:
        rig.actions.profile_start_timeout("developer")
    assert exc.value.code == "cao_error"
    with pytest.raises(ShelfError) as exc:
        rig.actions.start(_body())
    assert exc.value.code == "cao_error"
    assert rig.cao.count("POST", "/sessions") == 0
    rig.cao.mode = "slow"  # a lookup that times out is retryable, not still_starting
    with pytest.raises(ShelfError) as exc:
        rig.actions.start(_body(key=8))
    assert (exc.value.code, exc.value.retryable) == ("cao_timeout", True)
    assert exc.value.detail is None
    assert rig.cao.count("POST", "/sessions") == 0


def test_the_start_waits_exactly_what_its_page_was_told(tmp_path: Path) -> None:
    """Page wait >= backend wait: the page waits the reported n plus its own margin, and the Start
    with the same idempotency key waits n, even when CAO's answer changed in between or the
    allowance can no longer be read. Another key, or another profile, reads it again."""
    rig = _rig(tmp_path, HERMES_OPTIONS, start_allowance_seconds=430)
    rig.cao.start_allowances["developer"] = 1260
    key = f"{7:032x}"
    told = rig.actions.profile_start_timeout("developer", key)["start_timeout_seconds"]
    assert told == 1275
    rig.cao.start_allowances["developer"] = 9000
    rig.cao.unloadable_profiles.add("developer")
    seen = _spy(rig)
    rig.actions.start(_body())
    assert [t for m, _, t in seen if m == "POST"] == [float(told)]
    assert not [url for _, url, _ in seen if "/start-allowance" in url]
    rig.cao.unloadable_profiles.clear()
    seen.clear()
    with contextlib.suppress(ShelfError):  # the fake refuses a second session of the same body
        rig.actions.start(_body(key=9))
    assert [t for m, _, t in seen if m == "POST"] == [9015.0]


def test_a_reported_wait_expires_and_the_table_is_bounded(tmp_path: Path) -> None:
    from cao_shelf.actions import MAX_START_WAITS, START_WAIT_SECONDS

    rig = _rig(tmp_path, HERMES_OPTIONS, start_allowance_seconds=430)
    now = [1000.0]
    rig.actions._clock = lambda: now[0]
    rig.cao.start_allowances["developer"] = 1260
    rig.actions.profile_start_timeout("developer", f"{7:032x}")
    rig.cao.start_allowances["developer"] = 600
    now[0] += START_WAIT_SECONDS + 1
    seen = _spy(rig)
    rig.actions.start(_body())
    assert [t for m, _, t in seen if m == "POST"] == [615.0]  # read again
    for i in range(MAX_START_WAITS + 5):
        rig.actions.profile_start_timeout("developer", f"{100 + i:032x}")
    assert len(rig.actions._start_waits) == MAX_START_WAITS


def test_profile_name_and_key_are_quoted_and_checked(tmp_path: Path) -> None:
    rig = _rig(tmp_path, HERMES_OPTIONS, start_allowance_seconds=430)
    rig.cao.start_allowances["a b"] = 1260
    seen = _spy(rig)
    assert rig.actions.profile_start_timeout("a b") == {"start_timeout_seconds": 1275}
    assert [url for _, url, _ in seen] == [
        "http://127.0.0.1:9889/agents/profiles/a%20b/start-allowance"
    ]
    seen.clear()
    rig.actions.profile_start_timeout("../health")  # a slash is quoted, never a path of its own
    assert [url for _, url, _ in seen] == [
        "http://127.0.0.1:9889/agents/profiles/..%2Fhealth/start-allowance"
    ]
    for bad in ("", "x" * 201, "bad\x07name"):
        with pytest.raises(ShelfError) as exc:
            rig.actions.profile_start_timeout(bad)
        assert exc.value.code == "invalid_request"
    for bad_key in ("short", "k" * 65, "bad key with spaces!"):
        with pytest.raises(ShelfError) as exc:
            rig.actions.profile_start_timeout("developer", bad_key)
        assert exc.value.code == "invalid_request"
    client = CaoClient("http://127.0.0.1:9889", rig.opener)
    for name in ("", "x" * 201):
        with pytest.raises(ShelfError) as exc:
            client.profile_allowance(name)
        assert exc.value.code == "invalid_request"


# ------------------------------------------------------------------ Hermes: restart-safe revisions
def _poller(tmp: Path, now: List[float], base: int = 0) -> Poller:
    cao = sup.FakeCao("busy")
    opener = sup.FakeOpener(cao)
    return Poller(
        lambda url, obs: CaoClient(url, opener, observer=obs),
        lambda: dict(DEFAULTS),
        Ledger(tmp / "ledger.json", enabled=False),
        clock=lambda: now[0],
        revision_base=base,
    )


def test_a_restarted_backend_never_answers_unchanged_to_the_last_runs_revision(
    tmp_path: Path,
) -> None:
    """Copilot on #2048: after a restart the counter began at 0 again, so a page's ``since=``
    could match a new revision and the page kept obsolete cards."""
    now = [sup.clock_of("busy").timestamp()]
    first = _poller(tmp_path / "a", now, restart_revision_base(lambda: now[0]))
    first.tick()
    for _ in range(50):  # many changes in the first run
        first._signature = ""
        first.refresh_relays()
    kept = first.shelf()["revision"]
    now[0] += 30  # the backend restarts 30 s later
    second = _poller(tmp_path / "b", now, restart_revision_base(lambda: now[0]))
    second.tick()
    assert second.shelf()["revision"] > kept
    assert "unchanged" not in second.shelf(since=kept)
    current = second.shelf()["revision"]
    assert second.shelf(since=current) == {"revision": current, "unchanged": True}
    assert len(str(restart_revision_base(lambda: 9_999_999_999))) == 12  # ?since= takes 12 digits


def test_default_revisions_start_at_one(tmp_path: Path) -> None:
    """Kiro Crew's revisions are unchanged: the first projection is revision 1."""
    now = [sup.clock_of("busy").timestamp()]
    poller = _poller(tmp_path, now)
    poller.tick()
    assert poller.shelf()["revision"] == 1
