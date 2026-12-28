"""The CAO Shelf against a real cao-server and the real Claude Code CLI, answered by a fake model.

The ``claude_cao_server`` and ``fake_llm`` fixtures (``test/e2e/conftest.py``) give a real
cao-server whose ``claude`` is the binary under test, in a private tmux and a seeded temp
``$HOME`` that points Claude Code at ``FakeAnthropicServer``. The fake records every request
body, so a test can see the model that Claude Code asked for.

These tests drive shelf-core as the page backend does: ``Poller`` and ``Actions`` built as in
``apps/cao-shelf/shelf-core/cao_shelf/http.py`` (real ``CaoClient`` and ``CaoWriter`` over HTTP).
They prove that:

1. A model chosen at Start goes to CAO, CAO records it as honoured, Claude Code asks the model
   API for that model, and the Shelf Ask reaches the agent and gets the reply.
2. With no model, Claude Code asks for its own default.
3. When the provider does not take the model (mock_cli never does), the Shelf Start answer says
   ``model_honored: false``, as CAO records it.
4. Stop (plan, then execute) ends the real session.

Run locally (``claude`` on PATH, or ``CAO_E2E_CLAUDE_BIN``):

    uv run pytest -p no:cacheprovider -q --no-cov -o addopts= -m e2e \\
        test/e2e/test_cao_shelf_claude_code.py
"""

from __future__ import annotations

import json
import re
import sys
import time
import uuid
from pathlib import Path
from test.e2e.fake_llm import FakeAnthropicServer
from test.fixtures.cao_server import CaoServer
from typing import Any, Callable, Dict, Iterator, List, Optional, Tuple

import pytest
import requests

_SHELF_CORE = str(Path(__file__).resolve().parents[2] / "apps" / "cao-shelf" / "shelf-core")
if _SHELF_CORE not in sys.path:
    sys.path.insert(0, _SHELF_CORE)

from cao_shelf.actions import Actions, CaoWriter  # noqa: E402
from cao_shelf.cao import CaoClient, cao_session_name  # noqa: E402
from cao_shelf.config import DEFAULTS  # noqa: E402
from cao_shelf.ledger import Ledger  # noqa: E402
from cao_shelf.poller import Poller  # noqa: E402

pytestmark = [pytest.mark.e2e, pytest.mark.must_run("e2e-claude-fake")]

# A full model ID in CAO's MODEL_ID_RE alphabet, and not a Claude Code alias ("sonnet",
# "opus"), so no alias mapping can hide whether the chosen value reached the request.
MODEL = "test-vendor/shelf-e2e-model:1.0"

#: What may sit between ``ECHO:`` and the marker on the RAW screen: whitespace, any
#: ECMA-48 CSI (params 0x30-3F, intermediates 0x20-2F, final 0x40-7E) or an OSC
#: ended by BEL or ST. 2.1.352 moves the cursor there (``ECHO:\x1b[9G<marker>``)
#: where 2.1.139 printed a space; a later pin's styling or hyperlinks must not turn
#: the match into a false 90s timeout.
ECHO_GAP = r"(?:\s|\x1b\[[0-?]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\))*"


def _echoed_on_screen(marker: str, output: str) -> bool:
    return re.search("ECHO:" + ECHO_GAP + re.escape(marker), output) is not None


@pytest.mark.parametrize(
    "gap",
    [
        " ",
        "\x1b[9G",
        "\x1b[38;5;248m ",
        "\x1b]8;;https://example.invalid\x07",
        "\x1b]8;;\x1b\\",
        "\x1b[<5 q",
        "\x1b[2 @",
        "\r\n\x1b[2B",
    ],
    ids=[
        "space",
        "cursor-column",
        "sgr",
        "osc8-bel",
        "osc8-st",
        "csi-private",
        "csi-intermediate",
        "newline",
    ],
)
def test_the_echo_match_skips_csi_and_osc_between_echo_and_the_marker(gap):
    assert _echoed_on_screen("shelf-ask-abc", f"ECHO:{gap}shelf-ask-abc")


@pytest.mark.parametrize(
    "output",
    [
        "ECHO: shelf-ask-other",
        "ECHO:xshelf-ask-abc",
        "ECHO:\x1b[9Gxshelf-ask-abc",
        "ECHO:\x1b]8;;unterminated shelf-ask-abc",
        "shelf-ask-abc",
    ],
    ids=["other-marker", "printable", "printable-after-csi", "unterminated-osc", "no-echo"],
)
def test_the_echo_match_rejects_anything_else(output):
    assert not _echoed_on_screen("shelf-ask-abc", output)


def _wait_for(
    predicate: Callable[[], Tuple[bool, Any]], timeout: float = 90, name: str = "condition"
) -> Any:
    deadline = time.monotonic() + timeout
    last: Any = None
    while time.monotonic() < deadline:
        settled, last = predicate()
        if settled:
            return last
        time.sleep(0.5)
    pytest.fail(f"{name} did not settle within {timeout}s (last: {last!r})")


@pytest.fixture(scope="module")
def shelf(
    claude_cao_server: CaoServer, tmp_path_factory: pytest.TempPathFactory
) -> Iterator[Actions]:
    """shelf-core's Poller and Actions over the test CAO, wired as ``cao_shelf/http.py`` does."""
    settings = dict(DEFAULTS, cao_url=claude_cao_server.url)
    data = tmp_path_factory.mktemp("shelf_data")
    poller = Poller(
        lambda url, obs: CaoClient(url, observer=obs),
        lambda: settings,
        Ledger(data / "ledger.json", enabled=False),
    )
    actions = Actions(poller, lambda: settings, lambda url, obs: CaoWriter(url, observer=obs))
    poller.start()
    try:
        poller.shelf()  # the first read marks the poller active
        yield actions
    finally:
        poller.stop()


def _start(
    shelf: Actions, workdir: Path, model: Optional[str], provider: str = "claude_code"
) -> Dict[str, Any]:
    body: Dict[str, Any] = {
        "idempotency_key": uuid.uuid4().hex,
        "agent_profile": "developer",
        "provider": provider,
        "working_directory": str(workdir),
        "name": f"shelf-e2e-{uuid.uuid4().hex[:10]}",
    }
    if model is not None:
        body["model"] = model
    started: Dict[str, Any] = shelf.start(body)
    return started


def _turns_with(fake_llm: FakeAnthropicServer, marker: str) -> List[Dict[str, Any]]:
    """Agent turns that carry ``marker``. Claude Code also sends side requests (titles and the
    like) with other models, so a test reads only the turns of its own message."""
    return [b for b in fake_llm.agent_turns() if marker in json.dumps(b.get("messages", []))]


def _ask_and_wait(
    shelf: Actions, fake_llm: FakeAnthropicServer, started: Dict[str, Any]
) -> Tuple[str, List[Dict[str, Any]]]:
    marker = f"shelf-ask-{uuid.uuid4().hex}"
    out = shelf.ask(
        started["session"], {"conductor_id": started["conductor_id"], "message": marker}
    )
    assert out["accepted"] is True and out["terminal_id"] == started["conductor_id"], out
    turns = _wait_for(
        lambda: (bool(_turns_with(fake_llm, marker)), _turns_with(fake_llm, marker)),
        name="the fake model receives the Shelf Ask",
    )
    return marker, turns


def _delete(base: str, started: Dict[str, Any]) -> None:
    requests.delete(f"{base}/sessions/{cao_session_name(started['session'])}", timeout=30)


def test_a_model_chosen_at_start_reaches_claude_code(shelf, claude_cao_server, fake_llm, tmp_path):
    base = claude_cao_server.url
    started = _start(shelf, tmp_path, MODEL)
    try:
        assert started.get("model_honored") is True, started
        conductor = started["conductor_id"]
        term = requests.get(f"{base}/terminals/{conductor}", timeout=10).json()
        assert term["provider"] == "claude_code", term
        assert term["model"] == MODEL, term
        assert term["model_honored"] is True, term

        marker, turns = _ask_and_wait(shelf, fake_llm, started)
        assert {b.get("model") for b in turns} == {MODEL}, [b.get("model") for b in turns]

        def echoed() -> Tuple[bool, str]:
            output = requests.get(
                f"{base}/terminals/{conductor}/output", params={"mode": "full"}, timeout=10
            ).json()["output"]
            return _echoed_on_screen(marker, output), output[-400:]

        _wait_for(echoed, name="the scripted reply on the conductor's screen")
    finally:
        _delete(base, started)


def test_with_no_model_claude_code_uses_its_default(shelf, claude_cao_server, fake_llm, tmp_path):
    base = claude_cao_server.url
    started = _start(shelf, tmp_path, None)
    try:
        assert "model_honored" not in started, started
        term = requests.get(f"{base}/terminals/{started['conductor_id']}", timeout=10).json()
        assert term["model"] is None, term

        _, turns = _ask_and_wait(shelf, fake_llm, started)
        models = {b.get("model") for b in turns}
        # The CLI's own default, never a value left from another Start. Claude Code 2.1.114 sends
        # claude-sonnet-4-6; the test asks only for a claude-* ID, so a newer pinned CLI still passes.
        assert len(models) == 1 and MODEL not in models, models
        (default,) = models
        assert isinstance(default, str) and default.startswith("claude-"), default
    finally:
        _delete(base, started)


def test_the_shelf_reports_a_model_that_cao_did_not_apply(shelf, claude_cao_server, tmp_path):
    """mock_cli never applies a requested model (``providers/mock_cli.py`` ``honors_model``), so
    CAO records ``model_honored: false`` and the Shelf Start answer must say so: the page
    then tells the user the model was not used."""
    base = claude_cao_server.url
    started = _start(shelf, tmp_path, MODEL, provider="mock_cli")
    try:
        assert started["model_honored"] is False, started
        term = requests.get(f"{base}/terminals/{started['conductor_id']}", timeout=10).json()
        assert term["provider"] == "mock_cli" and term["model_honored"] is False, term
    finally:
        _delete(base, started)


def test_stop_through_the_shelf_ends_the_session(shelf, claude_cao_server, fake_llm, tmp_path):
    base = claude_cao_server.url
    started = _start(shelf, tmp_path, None)
    try:
        _ask_and_wait(shelf, fake_llm, started)  # a session that has done one turn
        plan = shelf.stop_plan({"scope": "named", "sessions": [started["session"]]})
        rows = [s for s in plan["sessions"] if s["name"] == started["session"]]
        assert rows, plan
        result = shelf.stop_execute(
            {
                "plan_id": plan["plan_id"],
                "sessions": [
                    {
                        "name": started["session"],
                        "last_active": rows[0]["last_active"],
                        "acknowledge_working": True,
                    }
                ],
            }
        )
        assert [r["outcome"] for r in result["results"]] == ["stopped"], result

        def gone() -> Tuple[bool, int]:
            code = requests.get(
                f"{base}/sessions/{cao_session_name(started['session'])}", timeout=10
            ).status_code
            return code == 404, code

        _wait_for(gone, timeout=30, name="CAO forgets the stopped session")
    finally:
        _delete(base, started)
