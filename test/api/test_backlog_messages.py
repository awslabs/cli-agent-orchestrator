"""Backlog wakes, part 3b: a message in the bound conductor's inbox (#1648).

With ``backlog.wake.message`` exactly true, a pass in `on` stores one message for ready work and
the inbox types it once the conductor is idle. The inbox rows here are real; only the typing is
replaced, except in the end-to-end test. Every limit must hold with the Stop hook's claim racing
the message, over a restart, and while the conductor is busy for hours.
"""

import json
import logging
import random
import re
import shlex
import sqlite3
import threading
from pathlib import Path
from test.api.test_backlog import (  # noqa: F401
    ARTIFACT,
    WORKPLACE,
    client,
    isolated,
    refresh,
    register,
    show,
    submit,
)
from test.api.test_backlog_attempts import (  # noqa: F401
    backlog_paths,
    clock,
    feed,
    observe,
    rows,
)
from test.api.test_backlog_claim import (
    CLAIM,
    claimed,
    counts,
    dry_surfaces,
    everything,
    keys,
)
from test.api.test_backlog_conductor import (  # noqa: F401
    CONDUCTOR,
    SESSION,
    cao,
    conductor_put,
    drop_row,
    end_launch,
    idp,
    terminal,
    worker,
)
from test.api.test_backlog_late import execute, iso, needs, reasons
from test.api.test_backlog_needs_you_feed import no_backlog_read, shared
from test.api.test_backlog_wakes import (  # noqa: F401
    KEY_CANARY,
    SECOND,
    TITLE_CANARY,
    configure,
    decisions,
    engine,
    normalise,
    own_needs_you,
    preview,
    ready,
    small,
    start,
    tick,
    wake_events,
)
from test.fixtures.backlog_refresh import only_the_tests_own_passes  # noqa: F401
from types import SimpleNamespace

import pytest
from click.testing import CliRunner

from cli_agent_orchestrator.cli.main import cli
from cli_agent_orchestrator.clients import database as db_client
from cli_agent_orchestrator.models.inbox import MessageStatus
from cli_agent_orchestrator.services.backlog import history
from cli_agent_orchestrator.services.backlog import wakes as wake_rules
from cli_agent_orchestrator.services.backlog.migration import connect
from cli_agent_orchestrator.services.inbox_service import inbox_service
from cli_agent_orchestrator.utils.sqlite_connection import closing_transaction

ON = {"mode": "on"}
SENDING = {"mode": "on", "message": True}
DOCS = Path(__file__).resolve().parents[2] / "docs" / "backlog.md"
OFF_FIXTURE = Path(__file__).resolve().parents[1] / "fixtures" / "backlog_message_off.json"
WITHDRAW = f"{WORKPLACE}/wakes/withdraw"
WITHDRAW_ROUTE = "/backlog/workplaces/{workplace}/wakes/withdraw"
SPACING = 1_800
SETTLE = 30


# ------------------------------------------------------------------ helpers


def on_surfaces(api, tmp_path, clock):
    """Every surface in `on`, before and after a claim, with ids made stable."""

    def stable(text):
        text = re.sub(r"(?<= wake )[0-9a-f]{12}(?=,)", "<id12>", normalise(text))
        return re.sub(r'(?<=")[0-9a-f]{32}(?=")', "<wake>", text)

    found = dry_surfaces(api, tmp_path, clock)
    key = {"Idempotency-Key": "stop-fixture"}
    found["claim"] = stable(api.post(CLAIM, params={"caller_id": CONDUCTOR}, headers=key).text)
    found["status_after"] = stable(api.get("/backlog/status", params={"workplace": "demo"}).text)
    found["preview_after"] = json.dumps([preview(api)["workplace_gate"], decisions(api)])
    ledger = api.get(f"{WORKPLACE}/wakes").json()["wakes"]
    found["ledger_after"] = json.dumps([[wake["path"], wake["status"]] for wake in ledger])
    found["leaf_help"] = CliRunner().invoke(cli, ["backlog", "wakes", "--help"]).output
    return found


# ------------------------------------------------------------------ off is the commit before


@pytest.mark.parametrize("wake", [ON, ON | {"message": False}])
def test_without_the_switch_every_surface_is_the_one_before(own_needs_you, tmp_path, clock, wake):
    """Captured on the commit before 3b, in `on`, before and after a claim."""
    _, settings, _ = own_needs_you
    configure(settings, wake, mcp=True)
    with client() as api:
        found = on_surfaces(api, tmp_path, clock)
    assert found == json.loads(OFF_FIXTURE.read_text())


@pytest.mark.parametrize(
    "wake", [{"mode": "dry_run", "message": True}, ON, ON | {"message": False}]
)
def test_no_message_is_stored_unless_the_switch_is_true_in_on(cao, box, tmp_path, clock, wake):
    database, settings, _ = cao
    configure(settings, wake, mcp=True)
    with client() as api:
        small(api, tmp_path, clock, "a-1")
        tick(api, clock, SPACING)
        assert WITHDRAW_ROUTE not in backlog_paths(api)
        assert api.post(WITHDRAW).content == api.post(f"{WORKPLACE}/nothing/here").content
        detail = api.get("/backlog/status", params={"workplace": "demo"}).json()["wake"]
        assert detail["message_path"] == "off"
    assert inbox(database) == [] and sent(database) == [] and box == []


# ------------------------------------------------------------------ the inbox under test


@pytest.fixture
def box(monkeypatch):
    """The terminals a delivery was asked for. The rows are real; nothing is typed."""
    asked = []
    monkeypatch.setattr(
        inbox_service,
        "deliver_pending_in_background",
        lambda terminal_id, **_: asked.append(terminal_id),
    )
    return asked


@pytest.fixture
def world(cao, box, tmp_path, clock):
    """``(open server, database, engines, asked)`` with messages on."""
    database, settings, engines = cao
    configure(settings, SENDING, mcp=True)
    return database, engines, box


def inbox(database):
    return rows(
        database,
        """SELECT sender_id, receiver_id, status, is_system_notice, message, last_error
           FROM inbox ORDER BY id""",
    )


def statuses(database):
    return [row[2] for row in inbox(database)]


def sent(database):
    """(status, inbox id) of every message wake, oldest first."""
    return rows(
        database, "SELECT status, inbox_id FROM backlog_wakes WHERE path='message' ORDER BY rowid"
    )


def outcomes(database):
    return [status for status, _ in sent(database)]


def newest(database):
    return rows(database, "SELECT MAX(id) FROM inbox")[0][0]


def mark(database, status, message_id=None):
    """What the inbox does to a row: claim it for typing, put it back, or give up."""
    assert db_client.update_message_status(message_id or newest(database), status)


def typed(database):
    mark(database, MessageStatus.DELIVERED)


def path_state(database):
    (found,) = rows(
        database,
        """SELECT message_path, consecutive_failures, stale_withdrawals
           FROM backlog_wake_workplace""",
    )
    return found


def last_wake(database):
    (found,) = rows(
        database, "SELECT last_real_wake_at, last_real_wake_launch_id FROM backlog_wake_workplace"
    )
    return found


def bound(database):
    return rows(database, "SELECT launch_id FROM backlog_conductors")[0][0]


def settle(api, clock):
    """Two passes: one sees the typed message, the next one is past the settle time."""
    refresh(api)
    tick(api, clock, SETTLE)


def named(message):
    """The item keys a message names."""
    return re.findall(r"(?:ready: |; )(\S+) \(", message.split(" [backlog ")[0])


# ------------------------------------------------------------------ one message


def test_a_pass_stores_one_message_for_the_conductor_and_asks_for_its_delivery(
    world, tmp_path, clock
):
    database, _, box = world
    with client() as api:
        receipt = small(api, tmp_path, clock, "a-1", "b-1", title='Fix "it"')
        ((status, inbox_id),) = sent(database)
        ((wake_id, terminal_id, refresh_id, gate, key),) = rows(
            database,
            """SELECT wake_id, conductor_terminal_id, refresh_id, conductor_gate, idempotency_key
               FROM backlog_wakes""",
        )
        shown = show(api, "a-1")["wake"]
    ((sender, receiver, state, notice, text, error),) = inbox(database)
    assert (sender, receiver, state, notice, error) == (CONDUCTOR, CONDUCTOR, "pending", 1, None)
    assert (status, inbox_id) == ("queued", newest(database))
    assert (terminal_id, refresh_id, gate, key) == (CONDUCTOR, receipt["refresh_id"], "live", None)
    assert box == [CONDUCTOR]
    first, second = text.split("\n")
    assert re.fullmatch(
        rf'ready: a-1 \(light\) "Fix \\"it\\""; b-1 \(light\) "Fix \\"it\\"" '
        rf"\[backlog demo wake {wake_id[:12]}, as of \d\d:\d\dZ\]",
        first,
    )
    assert second == (
        "This list may be out of date by the time you read it; "
        "check backlog_list or `cao backlog list --state ready --workplace demo`."
    )
    assert CONDUCTOR not in text and SESSION not in text
    assert counts(database, "a-1") == (1, clock[0], "message", 0, None)
    assert (shown["last_path"], shown["last_outcome"]) == ("message", "queued")
    # Nobody has seen it yet, so it doesn't hold back the hook.
    assert last_wake(database) == (None, None)


def test_nothing_is_sent_with_no_ready_work_and_the_skip_is_recorded_once(world, tmp_path, clock):
    database, _, _ = world
    with client() as api:
        start(api, tmp_path, clock)
        refresh(api)
        tick(api, clock, 300)
    assert inbox(database) == []
    skips = [payload["skip_reason"] for _, _, payload in wake_events(database, "wake_skipped")]
    assert skips == ["no_wake_ready"]


def test_a_second_pass_sends_nothing_while_one_waits(world, tmp_path, clock):
    database, _, box = world
    with client() as api:
        small(api, tmp_path, clock, "a-1")
        ready(api, "b-1")
        tick(api, clock, 300)
        assert preview(api)["workplace_gate"] == "outstanding_message"
        assert preview(api)["would_send"] == []
        assert decisions(api) == {"a-1": "spacing", "b-1": "would_wake"}
        detail = api.get("/backlog/status", params={"workplace": "demo"}).json()["wake"]
        assert detail["outstanding"] and detail["message_path"] == "ok"
        assert detail["workplace_gate"] == "outstanding_message"
        assert detail["last_skip_reason"] == "outstanding_message"
        assert tick(api, clock, 300)
    assert statuses(database) == ["pending"] and box == [CONDUCTOR]


def test_a_typed_message_settles_and_the_limits_count_from_when_it_was_seen(world, tmp_path, clock):
    database, _, _ = world
    with client() as api:
        small(api, tmp_path, clock, "a-1")
        launch = bound(database)
        typed(database)
        ready(api, "b-1")
        tick(api, clock, 60)
        seen = clock[0]
        assert outcomes(database) == ["queued"]
        tick(api, clock, SETTLE - 1)
        assert outcomes(database) == ["queued"]
        tick(api, clock, 1)
        assert outcomes(database) == ["pasted"]
        assert last_wake(database) == (seen, launch)
        assert counts(database, "a-1")[:3] == (1, seen, "message")
        assert preview(api)["workplace_gate"] == "conductor_spacing"
        clock[0] = seen + 299 * SECOND
        refresh(api)
        assert len(inbox(database)) == 1
        tick(api, clock, 1)
        # Only the item that wasn't in the first one: a-1 waits for its own spacing.
        assert [named(row[4]) for row in inbox(database)] == [["a-1"], ["b-1"]]


def test_a_message_put_back_after_it_looked_delivered_keeps_its_place(world, tmp_path, clock):
    database, _, _ = world
    with client() as api:
        small(api, tmp_path, clock, "a-1")
        typed(database)
        refresh(api)
        mark(database, MessageStatus.PENDING)
        tick(api, clock, 60)
        assert outcomes(database) == ["queued"]
        assert rows(database, "SELECT delivered_seen_at FROM backlog_wakes") == [(None,)]
        typed(database)
        # The settle time starts again with the second typing.
        refresh(api)
        assert outcomes(database) == ["queued"]
        tick(api, clock, SETTLE)
        assert outcomes(database) == ["pasted"]
    assert len(inbox(database)) == 1


# ------------------------------------------------------------------ taking a message back


def test_a_message_that_waited_for_the_spacing_is_replaced_and_costs_no_wake(
    world, tmp_path, clock
):
    database, _, _ = world
    with client() as api:
        small(api, tmp_path, clock, "a-1")
        first = counts(database, "a-1")[1]
        tick(api, clock, SPACING - 1)
        assert statuses(database) == ["pending"]
        tick(api, clock, 1)
        assert statuses(database) == ["failed", "pending"]
        assert outcomes(database) == ["withdrawn", "queued"]
        tick(api, clock, 1)
        # A wake resets the skip, so the same reason shows again after it.
        skips = [payload["skip_reason"] for _, _, payload in wake_events(database, "wake_skipped")]
        assert skips == ["outstanding_message"] * 2
        assert first < clock[0]
        assert counts(database, "a-1")[:3] == (1, clock[0] - SECOND, "message")
        assert path_state(database) == ("ok", 0, 1)
    assert inbox(database)[0][5].startswith("withdrawn")


def test_a_message_taken_back_restores_the_wake_before_it(world, tmp_path, clock):
    database, _, _ = world
    with client() as api:
        small(api, tmp_path, clock, "a-1")
        assert keys(claimed(api)) == ["a-1"]
        before = counts(database, "a-1")
        assert before == (1, clock[0], "stop_hook", 0, None)
        tick(api, clock, SPACING)
        assert counts(database, "a-1")[:3] == (2, clock[0], "message")
        assert api.post(WITHDRAW).json()["withdrawn"] is True
        assert counts(database, "a-1") == before


@pytest.mark.parametrize("change", ["parked", "started", "one_left"])
def test_a_message_goes_when_none_of_its_items_is_ready(world, tmp_path, clock, change):
    database, _, _ = world
    with client() as api:
        small(api, tmp_path, clock, "a-1", "b-1")
        gone = ("a-1", "b-1")[: 1 if change == "one_left" else 2]
        if change == "started":
            feed(api, 1)
        for key in gone:
            if change == "started":
                observe(api, key, ref=f"ext-{key}")
            else:
                submit(api, "park", key=key, reason="Later")
        tick(api, clock, 5)
        expected = ["pending"] if change == "one_left" else ["failed"]
        assert statuses(database) == expected
        # Not a sign that the conductor is stuck.
        assert path_state(database) == ("ok", 0, 0)


@pytest.mark.parametrize("change", ["ended", "reused", "row_gone", "cleared", "clear_pending"])
def test_no_message_waits_for_a_conductor_that_is_gone(world, tmp_path, clock, change):
    database, engines, _ = world
    with client() as api:
        small(api, tmp_path, clock, "a-1")
        if change in ("ended", "reused"):
            end_launch(CONDUCTOR)
        if change == "reused":
            terminal(CONDUCTOR)
        elif change == "row_gone":
            drop_row(database, CONDUCTOR)
        elif change.startswith("clear"):
            key = {"Idempotency-Key": "clear"}
            if change == "cleared":
                assert api.delete(f"{WORKPLACE}/conductor", headers=key).status_code == 202
            else:
                clear_during_the_pass(api, engines, key)
        tick(api, clock, 5)
        assert (statuses(database), outcomes(database)) == (["failed"], ["withdrawn"])
        tick(api, clock, SPACING)
        assert len(inbox(database)) == 1


def clear_during_the_pass(api, engines, key):
    """File the clear once the refresh has committed, so the pass finds it pending."""

    def file(slug):
        engine(engines).pause_before_wake = None
        assert api.delete(f"{WORKPLACE}/conductor", headers=key).status_code == 202

    engine(engines).pause_before_wake = file


def test_a_new_conductor_gets_its_own_message_and_the_old_one_none(world, tmp_path, clock):
    database, _, _ = world
    with client() as api:
        small(api, tmp_path, clock, "a-1")
        terminal("c0c0c0c0", "cao-next", profile="cao_conductor", cwd=str(tmp_path))
        assert conductor_put(api, {"terminal_id": "c0c0c0c0"}).status_code == 202
        tick(api, clock, 5)
    assert [(row[1], row[2]) for row in inbox(database)] == [
        (CONDUCTOR, "failed"),
        ("c0c0c0c0", "pending"),
    ]
    assert counts(database, "a-1")[0] == 1


def test_a_message_already_being_typed_is_recorded_and_not_sent_again(
    world, tmp_path, clock, monkeypatch
):
    """The inbox claims the row between the pass's look at it and its try to take it back."""
    database, _, _ = world
    real = db_client.withdraw_pending_message

    def late(message_id, note):
        typed(database)
        return real(message_id, note)

    with client() as api:
        small(api, tmp_path, clock, "a-1")
        monkeypatch.setattr(db_client, "withdraw_pending_message", late)
        tick(api, clock, SPACING)
        assert (statuses(database), outcomes(database)) == (["delivered"], ["queued"])
        seen = clock[0]
        tick(api, clock, SETTLE)
        assert outcomes(database) == ["pasted"]
        # It was read now, not when it was stored, so its item waits from now on.
        assert counts(database, "a-1")[:2] == (1, seen)
        clock[0] = seen + (SPACING - 1) * SECOND
        refresh(api)
        assert len(inbox(database)) == 1
        tick(api, clock, 1)
        assert len(inbox(database)) == 2


def test_only_a_waiting_notice_can_be_withdrawn(cao):
    terminal(CONDUCTOR)
    peer = db_client.create_inbox_message(CONDUCTOR, CONDUCTOR, "from an agent")
    notice = db_client.create_inbox_message(CONDUCTOR, CONDUCTOR, "x", is_system_notice=True)
    assert not db_client.withdraw_pending_message(peer.id, "withdrawn")
    assert not db_client.withdraw_pending_message(notice.id + 1, "withdrawn")
    assert db_client.withdraw_pending_message(notice.id, "withdrawn")
    assert not db_client.withdraw_pending_message(notice.id, "again")
    left = db_client.get_inbox_message(notice.id)
    assert (left.status, left.last_error, left.delivery_attempts) == (
        MessageStatus.FAILED,
        "withdrawn",
        0,
    )
    assert db_client.get_inbox_message(peer.id).status == MessageStatus.PENDING


# ------------------------------------------------------------------ a conductor that gets nothing


def test_a_conductor_that_never_shows_messages_is_given_up_on_and_you_are_told(
    world, tmp_path, clock
):
    database, _, _ = world
    with client() as api:
        small(api, tmp_path, clock, "a-1")
        for count in (1, 2):
            tick(api, clock, SPACING)
            assert path_state(database) == ("ok", 0, count)
            assert reasons(api) == []
        tick(api, clock, SPACING)
        since = clock[0]
        assert path_state(database) == ("stalled", 0, 3)
        for _ in range(4):
            tick(api, clock, SPACING)
        # The last one stays, so a person or a watch can still see it.
        assert statuses(database) == ["failed"] * 3 + ["pending"]
        assert counts(database, "a-1")[0] == 1
        assert preview(api)["workplace_gate"] == "wake_stalled"
        (row,) = [row for row in needs(api) if row["reason"] == "wake_stalled"]
        assert row == {
            "kind": "backlog_workplace",
            "id": "backlog:demo:wake_stalled",
            "waiting_since": iso(since),
            "workplace": "demo",
            "reason": "wake_stalled",
            "who": "user",
            "action": "cao backlog wakes --workplace demo",
        }
        # The hook still works, and only a message that arrives clears the state.
        assert keys(claimed(api)) == ["a-1"]
        assert path_state(database)[0] == "stalled"
        tick(api, clock, SPACING)
        typed(database)
        settle(api, clock)
        assert path_state(database) == ("ok", 0, 0)
        assert "wake_stalled" not in [reason for reason, _ in reasons(api)]


def test_a_stalled_path_still_takes_back_what_is_no_longer_ready(world, tmp_path, clock):
    """And it may send once more, or it could never find out that the conductor is back."""
    database, _, _ = world
    with client() as api:
        small(api, tmp_path, clock, "a-1")
        for _ in range(4):
            tick(api, clock, SPACING)
        submit(api, "park", key="a-1", reason="Later")
        tick(api, clock, 5)
        assert statuses(database) == ["failed"] * 4
        assert path_state(database)[0] == "stalled"
        ready(api, "b-1")
        tick(api, clock, 5)
        for _ in range(3):
            tick(api, clock, SPACING)
        assert statuses(database) == ["failed"] * 4 + ["pending"]


def test_three_failures_in_a_row_pause_the_path_and_you_are_told(world, tmp_path, clock):
    database, _, _ = world
    with client() as api:
        small(api, tmp_path, clock, "a-1", "b-1", "c-1", "d-1", "e-1")
        first = None
        for count in (1, 2, 3):
            mark(database, MessageStatus.FAILED)
            tick(api, clock, SPACING)
            first = first or clock[0]
            assert path_state(database) == ("failing" if count == 3 else "ok", count, 0)
            if count < 3:
                assert reasons(api) == []
                tick(api, clock, SPACING)
        tick(api, clock, SPACING)
        assert outcomes(database) == ["failed"] * 3
        assert len(inbox(database)) == 3
        assert preview(api)["workplace_gate"] == "wake_failing"
        (row,) = [row for row in needs(api) if row["reason"] == "wake_failing"]
        assert row["waiting_since"] == iso(first)
        assert row["action"] == "cao backlog wakes --workplace demo"
        # The text may have been typed, so a failure costs its wakes.
        assert counts(database, "a-1")[0] >= 1
        assert claimed(api)["items"]
        assert path_state(database) == ("ok", 0, 0)
        tick(api, clock, SPACING)
        assert len(inbox(database)) == 4


@pytest.mark.parametrize("feed", [True, False])
@pytest.mark.parametrize("path", ["stalled", "failing"])
def test_the_shared_list_has_the_paused_path_once_and_only_with_the_feed_on(
    own_needs_you, box, tmp_path, clock, monkeypatch, path, feed
):
    """Also not for a caller that the backlog's own route refuses."""
    database, settings, _ = own_needs_you
    configure(settings, SENDING | {"needs_you_feed": feed}, mcp=True)
    with client() as api:
        small(api, tmp_path, clock, "a-1", "b-1", "c-1", "d-1", "e-1")
        assert shared(api) == []
        for _ in range(3):
            if path == "failing":
                mark(database, MessageStatus.FAILED)
                tick(api, clock, SPACING)
            tick(api, clock, SPACING)
        assert path_state(database)[0] == path
        (own,) = [row for row in needs(api) if row["reason"] == f"wake_{path}"]
        row = {
            "kind": "backlog_workplace",
            "id": f"backlog:demo:wake_{path}",
            "waiting_since": own["waiting_since"],
        }
        assert [found for found in shared(api) if "wake_" in found["id"]] == [row] * feed
        assert len(shared(api)) == len(needs(api)) * feed
        forwarded = {"X-Forwarded-For": "192.0.2.7"}
        assert api.get(f"{WORKPLACE}/needs-you", headers=forwarded).status_code == 403
        with no_backlog_read(monkeypatch):
            assert api.get("/needs-you", headers=forwarded).json() == {"items": []}
            if not feed:
                assert shared(api) == []


def test_a_failed_message_holds_its_item_for_the_spacing(world, tmp_path, clock):
    database, _, _ = world
    with client() as api:
        small(api, tmp_path, clock, "a-1")
        mark(database, MessageStatus.FAILED)
        tick(api, clock, SPACING + 60)
        assert outcomes(database) == ["failed"]
        assert counts(database, "a-1")[:2] == (1, clock[0])
        tick(api, clock, SPACING - 1)
        assert len(inbox(database)) == 1
        tick(api, clock, 1)
        assert len(inbox(database)) == 2


@pytest.mark.parametrize("state", ["failing", "stalled"])
def test_a_new_launch_starts_with_a_clean_path(world, tmp_path, clock, state):
    database, _, _ = world
    with client() as api:
        small(api, tmp_path, clock, "a-1")
        execute(
            database,
            """UPDATE backlog_wake_workplace SET message_path=?, consecutive_failures=3,
               stale_withdrawals=3""",
            state,
        )
        refresh(api)
        assert path_state(database) == (state, 3, 3)
        end_launch(CONDUCTOR)
        terminal(CONDUCTOR)
        assert conductor_put(api).status_code == 202
        tick(api, clock, 5)
        assert path_state(database) == ("ok", 0, 0)
        assert statuses(database) == ["failed", "pending"]


def test_a_typed_message_ends_a_row_of_failures(world, tmp_path, clock):
    database, _, _ = world
    with client() as api:
        small(api, tmp_path, clock, "a-1")
        mark(database, MessageStatus.FAILED)
        refresh(api)
        tick(api, clock, SPACING)
        assert path_state(database)[1] == 1
        typed(database)
        settle(api, clock)
        assert path_state(database) == ("ok", 0, 0)


# ------------------------------------------------------------------ crashes and faults


def crash(monkeypatch, where):
    """Stop the server's work at one point, as a kill would: nothing after it runs."""

    class Killed(BaseException):
        pass

    def die(*args, **kwargs):
        raise Killed

    if where == "before_store":
        monkeypatch.setattr(wake_rules, "send", lambda *args, **kwargs: None)
    elif where == "after_store":
        monkeypatch.setattr(wake_rules, "_queued", lambda *args, **kwargs: True)
        monkeypatch.setattr(inbox_service, "deliver_pending_in_background", lambda *a, **k: None)
    else:
        real = db_client.withdraw_pending_message

        def withdrawn(message_id, note):
            assert real(message_id, note)
            die()

        monkeypatch.setattr(db_client, "withdraw_pending_message", withdrawn)
    return Killed


def test_a_crash_before_the_message_is_stored_sends_none_and_offers_the_item_later(
    world, tmp_path, clock, monkeypatch
):
    database, _, _ = world
    with monkeypatch.context() as patch, client() as api:
        crash(patch, "before_store")
        small(api, tmp_path, clock, "a-1")
        assert sent(database) == [("enqueuing", None)]
    with client() as api:
        tick(api, clock, 5)
        assert (outcomes(database), inbox(database)) == (["lost"], [])
        # Kept: the count says how often CAO tried, and a crash is not the inbox failing.
        assert counts(database, "a-1")[0] == 1 and path_state(database) == ("ok", 0, 0)
        tick(api, clock, SPACING)
        assert (outcomes(database), statuses(database)) == (["lost", "queued"], ["pending"])


@pytest.mark.parametrize("arrived", [False, True])
def test_a_crash_after_the_message_is_stored_finds_it_again(
    world, tmp_path, clock, monkeypatch, arrived
):
    database, _, _ = world
    with monkeypatch.context() as patch, client() as api:
        crash(patch, "after_store")
        small(api, tmp_path, clock, "a-1")
        assert sent(database) == [("enqueuing", None)]
        stored = newest(database)
    # Later notices of the same conductor must not hide it.
    for number in range(60):
        db_client.create_inbox_message(
            CONDUCTOR, CONDUCTOR, f"NOTIFY {number}", is_system_notice=True
        )
    if arrived:
        mark(database, MessageStatus.DELIVERED, stored)
    with client() as api:
        tick(api, clock, 5)
        assert sent(database) == [("queued", stored)]
        tick(api, clock, SETTLE)
        assert outcomes(database) == ["pasted" if arrived else "queued"]
    assert len(inbox(database)) == 61
    assert [p["inbox_id"] for _, _, p in wake_events(database, "wake_queued")] == [stored]


def test_a_crash_while_a_message_is_taken_back_gives_its_wake_back(
    world, tmp_path, clock, monkeypatch
):
    database, engines, _ = world
    with client() as api:
        small(api, tmp_path, clock, "a-1")
        clock[0] += SPACING * SECOND
        with monkeypatch.context() as patch:
            killed = crash(patch, "taking_back")
            with pytest.raises(killed):
                engine(engines).refresh("demo")
        assert (statuses(database), outcomes(database)) == (["failed"], ["queued"])
    with client() as api:
        refresh(api)
        assert (statuses(database), outcomes(database)) == (
            ["failed", "pending"],
            ["withdrawn", "queued"],
        )
        assert counts(database, "a-1")[0] == 1
        assert path_state(database) == ("ok", 0, 1)


def test_a_store_that_fails_is_not_repeated_and_never_fails_the_refresh(
    world, tmp_path, clock, monkeypatch, caplog
):
    from sqlalchemy.exc import OperationalError

    database, _, _ = world

    def locked(*args, **kwargs):
        raise OperationalError("INSERT error-canary", {}, Exception("database is locked"))

    with client() as api:
        with monkeypatch.context() as patch:
            patch.setattr(db_client, "create_inbox_message", locked)
            small(api, tmp_path, clock, "a-1")
        assert sent(database) == [("enqueuing", None)]
        # This server knows its own send is over, so it needs no restart to clear it up.
        tick(api, clock, 1)
        assert outcomes(database) == ["lost"]
    assert "error-canary" not in caplog.text


def test_a_receiver_that_goes_while_the_message_is_stored_is_orphaned(
    world, tmp_path, clock, monkeypatch
):
    database, _, box = world
    real = db_client.create_inbox_message

    def gone(*args, **kwargs):
        drop_row(database, CONDUCTOR)
        return real(*args, **kwargs)

    monkeypatch.setattr(db_client, "create_inbox_message", gone)
    with client() as api:
        small(api, tmp_path, clock, "a-1")
    assert (outcomes(database), inbox(database), box) == (["orphaned"], [], [])


def test_a_receiver_that_goes_while_the_message_waits_is_orphaned(world, tmp_path, clock):
    database, _, _ = world
    with client() as api:
        small(api, tmp_path, clock, "a-1")
        drop_row(database, CONDUCTOR)
        # The inbox's own sweep fails the messages of a terminal that is gone.
        mark(database, MessageStatus.FAILED)
        tick(api, clock, 5)
        assert outcomes(database) == ["orphaned"]
        assert path_state(database) == ("ok", 0, 0)


def test_a_conductor_that_ends_right_before_the_store_gets_nothing(
    world, tmp_path, clock, monkeypatch
):
    database, _, box = world
    real = wake_rules.send

    def ended(*args, **kwargs):
        end_launch(CONDUCTOR)
        terminal(CONDUCTOR)
        return real(*args, **kwargs)

    monkeypatch.setattr(wake_rules, "send", ended)
    with client() as api:
        small(api, tmp_path, clock, "a-1")
    assert (outcomes(database), inbox(database), box) == (["withdrawn"], [], [])
    assert counts(database, "a-1")[:3] == (0, None, None)


def test_a_row_the_inbox_no_longer_has_is_lost(world, tmp_path, clock):
    database, _, _ = world
    with client() as api:
        small(api, tmp_path, clock, "a-1")
        execute(database, "DELETE FROM inbox")
        tick(api, clock, 5)
        assert outcomes(database) == ["lost"]
        assert path_state(database) == ("ok", 1, 0)


def test_no_lock_is_held_while_the_inbox_is_called(world, tmp_path, clock, monkeypatch):
    """The inbox helpers open their own session on this file, so an open transaction would block.

    The server's other writers may hold the database for a moment, so the probe waits for those. A
    transaction of the caller's own would never end while it waits.
    """
    database, engines, _ = world
    calls = []

    def free(name):
        real = getattr(db_client, name)

        def probe(*args, **kwargs):
            with closing_transaction(sqlite3.connect(database, timeout=5)) as connection:
                connection.execute("BEGIN IMMEDIATE")
            lock = engine(engines)._lock("demo")
            held = not lock.acquire(timeout=0)
            if not held:
                lock.release()
            calls.append((name, held))
            return real(*args, **kwargs)

        monkeypatch.setattr(db_client, name, probe)

    free("create_inbox_message")
    free("withdraw_pending_message")
    with client() as api:
        small(api, tmp_path, clock, "a-1")
        tick(api, clock, SPACING)
        assert keys(claimed(api)) == ["a-1"]
    stores = [held for name, held in calls if name == "create_inbox_message"]
    assert stores == [False, False]
    assert "withdraw_pending_message" in dict(calls)


# ------------------------------------------------------------------ the hook and the message


def test_a_claim_takes_the_waiting_message_back_before_it_hands_over(world, tmp_path, clock):
    database, _, _ = world
    with client() as api:
        small(api, tmp_path, clock, "a-1", "b-1")
        clock[0] += 60 * SECOND
        ready(api, "c-1")
        refresh(api)
        body = claimed(api)
        assert keys(body) == ["a-1", "b-1", "c-1"]
        assert [item["wake_count"] for item in body["items"]] == [1, 1, 1]
        assert (statuses(database), outcomes(database)) == (["failed"], ["withdrawn"])
        assert path_state(database) == ("ok", 0, 0)
        # And nothing follows: the next pass finds every item just handed over.
        tick(api, clock, 300)
        assert len(inbox(database)) == 1


def test_an_item_of_the_message_that_the_claim_leaves_out_is_sent_later(
    world, tmp_path, clock, cao
):
    database, _, _ = world
    configure(cao[1], SENDING | {"max_items": 2}, mcp=True)
    with client() as api:
        small(api, tmp_path, clock, "a-1", "b-1")
        ready(api, "c-1", priority=5)
        tick(api, clock, 60)
        assert keys(claimed(api)) == ["c-1", "a-1"]
        assert statuses(database) == ["failed"]
        assert counts(database, "b-1")[:3] == (0, None, None)
        tick(api, clock, 299)
        assert len(inbox(database)) == 1
        tick(api, clock, 1)
        assert named(inbox(database)[-1][4]) == ["b-1"]


@pytest.mark.parametrize("state", ["being_typed", "being_stored"])
def test_a_claim_gets_nothing_while_a_message_is_on_its_way(
    world, tmp_path, clock, monkeypatch, state
):
    database, _, _ = world
    answers = []
    with client() as api:
        if state == "being_stored":
            real = db_client.create_inbox_message

            def store(*args, **kwargs):
                answers.append(claimed(api))
                return real(*args, **kwargs)

            monkeypatch.setattr(db_client, "create_inbox_message", store)
        small(api, tmp_path, clock, "a-1")
        if state == "being_typed":
            typed(database)
            ready(api, "b-1")
            refresh(api)
            answers.append(claimed(api))
        assert [answer["items"] for answer in answers] == [[]]
        assert outcomes(database) == ["queued"]
        assert counts(database, "a-1")[0] == 1


def test_a_claim_that_loses_the_message_to_the_typing_hands_over_nothing(
    world, tmp_path, clock, monkeypatch
):
    database, _, _ = world
    real = db_client.withdraw_pending_message

    def late(message_id, note):
        typed(database)
        return real(message_id, note)

    with client() as api:
        small(api, tmp_path, clock, "a-1")
        monkeypatch.setattr(db_client, "withdraw_pending_message", late)
        assert claimed(api) == {"items": []}
        assert (statuses(database), outcomes(database)) == (["delivered"], ["queued"])


def test_a_claim_with_nothing_to_give_leaves_the_message(world, tmp_path, clock):
    database, _, _ = world
    with client() as api:
        small(api, tmp_path, clock, "a-1")
        execute(database, "UPDATE backlog_projection SET computed_at=0")
        assert claimed(api) == {"items": []}
        assert statuses(database) == ["pending"]


def test_a_worker_cannot_make_the_message_go(world, tmp_path, clock):
    database, _, _ = world
    with client() as api:
        small(api, tmp_path, clock, "a-1")
        other, _ = worker(bound(database))
        before = everything(database)
        assert claimed(api, caller=other) == {"items": []}
        assert everything(database) == before and statuses(database) == ["pending"]


def test_a_message_right_after_a_claim_waits_for_the_interval(world, tmp_path, clock):
    database, _, _ = world
    with client() as api:
        start(api, tmp_path, clock)
        ready(api, "a-1")
        refresh(api)
        assert keys(claimed(api)) == ["a-1"]
        ready(api, "b-1")
        tick(api, clock, 299)
        assert statuses(database) == ["failed"]
        tick(api, clock, 1)
        assert statuses(database) == ["failed", "pending"]


def test_the_hook_and_the_pass_at_once_give_each_item_once(world, tmp_path, clock, monkeypatch):
    """Whichever wins, the conductor is given the item by one of them."""
    database, engines, _ = world
    with client() as api:
        start(api, tmp_path, clock)
        refresh(api)
        for number in range(6):
            key = f"r-{number}"
            ready(api, key)
            clock[0] += 301 * SECOND
            gate = threading.Barrier(3)
            answers = []

            def ask():
                gate.wait()
                answers.append(claimed(api))

            def run():
                gate.wait()
                engine(engines).refresh("demo")

            threads = [threading.Thread(target=target) for target in (ask, ask, run)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(20)
            given = sum(key in keys(answer) for answer in answers)
            live = rows(database, "SELECT message FROM inbox WHERE status='pending'")
            assert given + sum(key in named(text) for (text,) in live) <= 1
            assert len(live) <= 1
            assert counts(database, key)[0] <= 1


# ------------------------------------------------------------------ never a flood


@pytest.mark.parametrize("seed", range(4))
def test_the_limits_hold_over_days_of_a_conductor_that_comes_and_goes(
    world, tmp_path, clock, seed, monkeypatch
):
    """Random turns, busy hours, claims, failures and restarts. The oracle is what was seen."""
    database, _, _ = world
    luck = random.Random(seed)
    items = ["a-1", "b-1", "c-1", "d-1"]
    seen: list[tuple[int, list[str]]] = []

    def one_day(api, steps):
        for _ in range(steps):
            clock[0] += luck.choice([20, 60, 300, 300, 900, 1_800]) * SECOND
            waiting = rows(database, "SELECT id, message FROM inbox WHERE status='pending'")
            assert len(waiting) <= 1
            step = luck.random()
            if step < 0.25 and waiting:
                mark(database, MessageStatus.DELIVERED, waiting[0][0])
                seen.append((clock[0], named(waiting[0][1])))
            elif step < 0.3 and waiting:
                mark(database, MessageStatus.FAILED, waiting[0][0])
            elif step < 0.5:
                body = claimed(api)
                if body["items"]:
                    seen.append((clock[0], keys(body)))
            refresh(api)

    with client() as api:
        small(api, tmp_path, clock, *items)
        one_day(api, 40)
    with client() as api:
        one_day(api, 40)
        episodes = {key: show(api, key)["episode_id"] for key in items}
    assert seen and all(episodes.values())
    times = [at for at, _ in seen]
    assert all(later - at >= 300 * SECOND for at, later in zip(times, times[1:]))
    for key in items:
        own = [at for at, given in seen if key in given]
        assert len(own) <= 3
        assert all(later - at >= SPACING * SECOND for at, later in zip(own, own[1:]))
        assert counts(database, key)[0] <= 3


# ------------------------------------------------------------------ nobody's answer


def test_the_message_opens_and_closes_no_wait(world, tmp_path, clock):
    """Somebody waits for the conductor, and the conductor waits for a worker."""
    from cli_agent_orchestrator.models.delegation import EdgeSource
    from cli_agent_orchestrator.models.terminal import TerminalStatus
    from cli_agent_orchestrator.services import terminal_service
    from cli_agent_orchestrator.services.status_monitor import status_monitor

    database, _, _ = world
    with pytest.MonkeyPatch.context() as patch, client() as api:
        start(api, tmp_path, clock)
        refresh(api)
        other, _ = worker(bound(database))
        asked = db_client.create_inbox_message(other, CONDUCTOR, "question")
        db_client.create_delegation_edge(
            other, CONDUCTOR, EdgeSource.SEND_MESSAGE, message_id=asked.id
        )
        db_client.create_delegation_edge(CONDUCTOR, other, EdgeSource.ASSIGN)
        mark(database, MessageStatus.DELIVERED, asked.id)
        before = rows(database, "SELECT * FROM delegation_edges ORDER BY id")
        ready(api, "a-1")
        refresh(api)
        patch.setattr(status_monitor, "get_status", lambda terminal_id: TerminalStatus.IDLE)
        patch.setattr(terminal_service, "dispatch_input", lambda *args, **kwargs: 0)
        patch.setattr(type(inbox_service), "_confirm_submitted", lambda *args, **kwargs: True)
        assert inbox_service.deliver_pending(CONDUCTOR) == 1
        assert statuses(database) == ["delivered", "delivered"]
        assert rows(database, "SELECT * FROM delegation_edges ORDER BY id") == before
        assert db_client.newest_replies() == {}


# ------------------------------------------------------------------ taking it back by hand


def test_an_operator_can_take_the_message_back(world, tmp_path, clock):
    database, _, _ = world
    with client() as api:
        start(api, tmp_path, clock)
        refresh(api)
        assert api.post(WITHDRAW).json() == {"withdrawn": False, "wake_id": None}
        ready(api, "a-1")
        refresh(api)
        ((wake_id,),) = rows(database, "SELECT wake_id FROM backlog_wakes")
        assert api.post(WITHDRAW).json() == {"withdrawn": True, "wake_id": wake_id}
        assert (statuses(database), outcomes(database)) == (["failed"], ["withdrawn"])
        assert path_state(database) == ("ok", 0, 0)
        assert api.post(WITHDRAW).json() == {"withdrawn": False, "wake_id": None}
        refresh(api)
        typed(database)
        assert api.post(WITHDRAW).json()["withdrawn"] is False
        assert outcomes(database) == ["withdrawn", "queued"]
        assert api.post("/backlog/workplaces/other/wakes/withdraw").status_code == 404


def test_withdraw_is_for_the_local_operator(world, tmp_path, clock, monkeypatch):
    database, _, _ = world
    with client() as api:
        small(api, tmp_path, clock, "a-1")
        assert api.post(WITHDRAW, headers={"X-Forwarded-For": "10.0.0.1"}).status_code == 403
        monkeypatch.setattr("cli_agent_orchestrator.api.backlog._local_installation", lambda: False)
        assert api.post(WITHDRAW).status_code == 403
    assert statuses(database) == ["pending"]


def test_withdraw_refuses_a_request_with_an_agents_caller_id(world, tmp_path, clock):
    database, _, _ = world
    with client() as api:
        small(api, tmp_path, clock, "a-1")
        worker_id, _ = worker(bound(database))
        for caller in (CONDUCTOR, worker_id, "deadbeef", ""):
            refused = api.post(WITHDRAW, params={"caller_id": caller})
            assert refused.status_code == 403, refused.text
            assert refused.json()["detail"] == "advisory local operator required"
        assert (statuses(database), outcomes(database)) == (["pending"], ["queued"])
        assert api.post(WITHDRAW).json()["withdrawn"] is True


def leaf_calls(monkeypatch, api):
    """Let `cao backlog` talk to the server under test."""
    from cli_agent_orchestrator.cli.commands import backlog as leaf

    for method in ("get", "post"):

        def call(url, *, method=method, timeout=None, allow_redirects=None, **kwargs):
            return getattr(api, method)("/backlog" + url.split("/backlog", 1)[1], **kwargs)

        monkeypatch.setattr(leaf.api_http, method, call)


def test_the_leaf_takes_the_message_back(world, tmp_path, clock, monkeypatch):
    database, _, _ = world

    def run(*arguments):
        return CliRunner().invoke(cli, ["backlog", "wakes", "--workplace", "demo", *arguments])

    with client() as api:
        small(api, tmp_path, clock, "a-1")
        leaf_calls(monkeypatch, api)
        for other in (["--preview"], ["--after", "1"]):
            refused = run("--withdraw", *other)
            assert refused.exit_code == 1 and "can't be used with --withdraw" in refused.output
        monkeypatch.setenv("CAO_TERMINAL_ID", CONDUCTOR)
        assert run("--withdraw").exit_code == 1
        monkeypatch.delenv("CAO_TERMINAL_ID")
        assert statuses(database) == ["pending"]
        assert run("--withdraw").output == "The waiting message was taken back.\n"
        assert run("--withdraw").output == "No message is waiting to be typed.\n"
        refresh(api)
        assert json.loads(run("--withdraw", "--json").output)["withdrawn"] is True
        assert "--withdraw" in run("--help").output


@pytest.mark.parametrize("wake", [ON, {"mode": "dry_run", "message": True}])
def test_the_leaf_has_no_withdraw_without_messages(cao, wake):
    configure(cao[1], wake, mcp=True)
    arguments = ["backlog", "wakes", "--workplace", "demo"]
    assert "withdraw" not in CliRunner().invoke(cli, [*arguments, "--help"]).output
    refused = CliRunner().invoke(cli, [*arguments, "--withdraw"])
    assert refused.exit_code == 2 and "No such option" in refused.output


@pytest.mark.parametrize("refreshed", [False, True])
def test_the_documented_steps_switch_messages_off(
    world, tmp_path, clock, monkeypatch, cao, refreshed
):
    """The steps are read from the docs and done in their order.

    ``refreshed``: a refresh between the first two sends a new message, as the docs say.
    """
    database, _, _ = world
    guide = DOCS.read_text().split("To switch messages off, ", 1)[1].split("\n\n", 2)[1]
    steps = re.findall(r"^\d\. (.+(?:\n   .+)*)", guide, re.MULTILINE)
    with client() as api:
        small(api, tmp_path, clock, "a-1")
        leaf_calls(monkeypatch, api)
        for step in steps[:-1]:
            command = re.search(r"`cao (.+?)`", step)
            if command is None:
                assert "`backlog.wake.message` to `false`" in step
                configure(cao[1], SENDING | {"message": False}, mcp=True)
                continue
            done = CliRunner().invoke(cli, shlex.split(command[1].replace("SLUG", "demo")))
            assert (done.exit_code, done.output) == (0, "The waiting message was taken back.\n")
            if refreshed:
                refresh(api)
        assert "Restart" in steps[-1]
    left = ["failed", "pending"] if refreshed else ["failed"]
    assert statuses(database) == left
    with client() as api:
        ready(api, "b-1")
        tick(api, clock, SPACING)
        tick(api, clock, SPACING)
        # Nothing new is sent. One that was sent before the restart still waits for the inbox.
        assert statuses(database) == left


# ------------------------------------------------------------------ events and logs


def test_events_and_logs_name_nothing(world, tmp_path, clock, caplog):
    database, _, _ = world
    with caplog.at_level(logging.DEBUG), client() as api:
        start(api, tmp_path, clock)
        ready(api, KEY_CANARY, title=TITLE_CANARY)
        refresh(api)
        launch = bound(database)
        typed(database)
        settle(api, clock)
        tick(api, clock, SPACING)
        tick(api, clock, SPACING)
        assert outcomes(database) == ["pasted", "withdrawn", "queued"]
        ids = [
            wake_id
            for (wake_id,) in rows(database, "SELECT wake_id FROM backlog_wakes ORDER BY rowid")
        ]
    assert TITLE_CANARY in inbox(database)[0][4]

    def payloads(kind):
        found = [payload for _, _, payload in wake_events(database, kind)]
        for payload in found:
            assert history.BacklogEvent(**payload)
            payload.pop("history_id")
        return found

    assert payloads("wake_sent")[0] == {
        "wake_id": ids[0],
        "path": "message",
        "item_count": 1,
        "conductor_launch_id": launch,
        "simulated": False,
    }
    assert payloads("wake_queued") == [
        {"wake_id": wake_id, "inbox_id": number} for number, wake_id in enumerate(ids, start=1)
    ]
    assert payloads("wake_delivered") == [
        {"wake_id": ids[0], "delivery": "pasted"},
        {"wake_id": ids[1], "delivery": "withdrawn"},
    ]
    texts = [
        text
        for (text,) in rows(
            database,
            "SELECT payload FROM backlog_history WHERE kind GLOB 'backlog.wake_*' "
            "UNION ALL SELECT payload FROM cao_events WHERE kind GLOB 'backlog.wake_*'",
        )
    ]
    logged = [record.getMessage() for record in caplog.records if ".backlog" in record.name]
    for canary in (TITLE_CANARY, KEY_CANARY, CONDUCTOR, SESSION):
        assert not any(canary in text for text in texts + logged), canary


@pytest.mark.parametrize("delivery", ["typed", "", 1])
def test_an_unknown_delivery_is_not_an_event(delivery):
    with pytest.raises(ValueError):
        history.BacklogEvent(history_id="0" * 36, wake_id="a" * 32, delivery=delivery)


# ------------------------------------------------------------------ smaller rules


@pytest.mark.parametrize("mode", ["dry_run", "on"])
@pytest.mark.parametrize("message", [True, False])
def test_only_on_with_the_switch_sends(mode, message):
    settings = wake_rules.WakeSettings(mode, message=message)
    assert settings.sends is (mode == "on" and message)


def test_a_title_is_cleaned_quoted_and_cut_in_the_message(world, tmp_path, clock):
    database, _, _ = world
    with client() as api:
        small(api, tmp_path, clock, "a-1", title='run\tnow "x"' + "y" * 80)
    first, _ = inbox(database)[0][4].split("\n")
    assert first.startswith('ready: a-1 (light) "run now \\"x\\"' + "y" * 49 + '" [backlog demo ')


def test_a_claim_that_took_the_message_back_too_slowly_hands_over_nothing(
    world, tmp_path, clock, monkeypatch
):
    """The hook has given up by then, so the items must not count as handed over."""
    database, _, _ = world
    times = iter([10.0, 11.0])
    with client() as api:
        small(api, tmp_path, clock, "a-1")
        with monkeypatch.context() as patch:
            patch.setattr(wake_rules, "time", SimpleNamespace(monotonic=lambda: next(times)))
            assert claimed(api) == {"items": [], "reason": "busy"}
        assert statuses(database) == ["failed"]
        tick(api, clock, 1)
        assert statuses(database) == ["failed", "pending"]
        assert counts(database, "a-1")[0] == 1


def test_a_second_write_that_fails_still_delivers_and_is_made_up_for(
    world, tmp_path, clock, monkeypatch
):
    database, _, box = world

    def locked(*args):
        raise sqlite3.OperationalError("database is locked")

    with client() as api:
        with monkeypatch.context() as patch:
            patch.setattr(wake_rules, "_queued", locked)
            small(api, tmp_path, clock, "a-1")
        assert sent(database) == [("enqueuing", None)] and box == [CONDUCTOR]
        tick(api, clock, 1)
        assert sent(database) == [("queued", 1)] and len(inbox(database)) == 1


def test_another_notice_with_the_same_row_id_is_not_the_message(world, tmp_path, clock):
    """SQLite gives a deleted last row's id to the next row."""
    database, _, _ = world
    with client() as api:
        small(api, tmp_path, clock, "a-1")
        old = newest(database)
        execute(database, "DELETE FROM inbox")
        other = db_client.create_inbox_message(
            CONDUCTOR, CONDUCTOR, "NOTIFY x", is_system_notice=True
        )
        assert other.id == old
        tick(api, clock, SPACING)
        assert outcomes(database) == ["lost"]
        assert statuses(database) == ["pending"]


@pytest.mark.parametrize("linked", [True, False])
def test_a_wakes_message_is_found_and_a_linked_one_without_reading_the_inbox(
    world, tmp_path, clock, monkeypatch, linked
):
    """Every pass and hook call looks for it, and the inbox is never emptied."""
    database, _, _ = world

    def look():
        steps = []
        with connect(database, "read") as connection:
            connection.set_progress_handler(lambda: steps.append(1), 1)
            (row,) = wake_rules._outstanding(connection, "demo")
        found = [row[name] for name in ("status", "message_id", "message_status", "receiver")]
        return found, len(steps)

    with client() as api, monkeypatch.context() as patch:
        if not linked:
            crash(patch, "after_store")
        small(api, tmp_path, clock, "a-1")
        stored = newest(database)
        expected = ["queued" if linked else "enqueuing", stored, "pending", 1]
        assert sent(database) == [(expected[0], stored if linked else None)]
        found, before = look()
        assert found == expected
        execute(
            database,
            """INSERT INTO inbox (sender_id, receiver_id, message, status, is_system_notice)
               WITH RECURSIVE n(i) AS (SELECT 1 UNION ALL SELECT i+1 FROM n WHERE i<500)
               SELECT ?, ?, 'NOTIFY ' || i, 'delivered', 1 FROM n""",
            CONDUCTOR,
            CONDUCTOR,
        )
        found, after = look()
        assert found == expected
        if linked:
            assert after == before


def test_an_old_launchs_message_does_not_start_the_new_ones_interval(world, tmp_path, clock):
    database, _, _ = world
    with client() as api:
        small(api, tmp_path, clock, "a-1", "b-1")
        typed(database)
        refresh(api)
        end_launch(CONDUCTOR)
        terminal(CONDUCTOR)
        assert conductor_put(api).status_code == 202
        tick(api, clock, SETTLE)
        assert outcomes(database)[0] == "pasted"
        assert last_wake(database) == (None, None)
        # The items were shown a moment ago, so they still wait for their own spacing.
        assert decisions(api) == {"a-1": "spacing", "b-1": "spacing"}


def test_a_clock_that_steps_back_settles_the_message_and_blocks_nothing(world, tmp_path, clock):
    database, _, _ = world
    with client() as api:
        small(api, tmp_path, clock, "a-1")
        typed(database)
        refresh(api)
        tick(api, clock, -600)
        assert outcomes(database) == ["pasted"]
        assert last_wake(database)[0] == counts(database, "a-1")[1] == clock[0]


def test_an_outcome_is_recorded_even_when_the_pass_must_wait(world, tmp_path, clock):
    from test.api.test_backlog_wakes import skip_next_pass

    database, engines, _ = world
    with client() as api:
        small(api, tmp_path, clock, "a-1")
        typed(database)
        refresh(api)
        skip_next_pass(engines, database)
        tick(api, clock, SETTLE)
        assert outcomes(database) == ["pasted"]


def test_a_crash_leaves_the_failure_count_alone_but_a_lost_row_adds_to_it(world, tmp_path, clock):
    database, _, _ = world
    with client() as api:
        small(api, tmp_path, clock, "a-1")
        execute(database, "DELETE FROM inbox")
        refresh(api)
        first = clock[0]
        for _ in range(2):
            tick(api, clock, SPACING)
            execute(database, "DELETE FROM inbox")
            tick(api, clock, 1)
        assert path_state(database) == ("failing", 3, 0)
        (row,) = [row for row in needs(api) if row["reason"] == "wake_failing"]
        assert row["waiting_since"] == iso(first)


def test_a_paused_path_is_not_shown_without_messages_or_a_live_conductor(
    world, tmp_path, clock, cao
):
    database, _, _ = world
    with client() as api:
        small(api, tmp_path, clock, "a-1")
        execute(database, "UPDATE backlog_wake_workplace SET message_path='failing'")
        assert "wake_failing" in [row["reason"] for row in needs(api)]
        end_launch(CONDUCTOR)
        assert "wake_failing" not in [row["reason"] for row in needs(api)]
        terminal(CONDUCTOR)
    configure(cao[1], ON, mcp=True)
    with client() as api:
        assert conductor_put(api).status_code == 202
        refresh(api)
        assert "wake_failing" not in [row["reason"] for row in needs(api)]


def test_a_message_whose_wake_another_server_called_lost_is_taken_back(
    world, tmp_path, clock, monkeypatch
):
    """A new server's first pass can come while the old one is still storing its message."""
    database, _, _ = world
    real = db_client.create_inbox_message

    def store(*args, **kwargs):
        with connect(database, "write") as connection:
            wake_rules._sync(connection, "demo", (), clock[0], False)
        return real(*args, **kwargs)

    with client() as api:
        with monkeypatch.context() as patch:
            patch.setattr(db_client, "create_inbox_message", store)
            small(api, tmp_path, clock, "a-1")
        assert (outcomes(database), statuses(database)) == (["lost"], ["failed"])
        tick(api, clock, SPACING)
        assert statuses(database) == ["failed", "pending"]


def test_a_message_goes_while_its_items_source_is_down(world, tmp_path, clock):
    """The episode is only suspended, so the item is still listed with a gate that fails."""
    database, _, _ = world
    with client() as api:
        start(api, tmp_path, clock)
        feed(api, 1)
        ready(api, "a-1", source_key="feed")
        refresh(api)
        assert statuses(database) == ["pending"]
        episode = show(api, "a-1")["episode_id"]
        feed(api, 2, health="degraded")
        tick(api, clock, 5)
        assert show(api, "a-1")["episode_id"] == episode
        assert statuses(database) == ["failed"]


def test_a_message_that_cannot_be_taken_back_now_stays_and_the_pass_goes_on(
    world, tmp_path, clock, monkeypatch, caplog
):
    database, _, _ = world

    def broken(*args):
        raise RuntimeError("error-canary")

    with client() as api:
        small(api, tmp_path, clock, "a-1")
        with monkeypatch.context() as patch:
            patch.setattr(db_client, "withdraw_pending_message", broken)
            tick(api, clock, SPACING)
        assert (statuses(database), outcomes(database)) == (["pending"], ["queued"])
        skips = [payload["skip_reason"] for _, _, payload in wake_events(database, "wake_skipped")]
        assert skips == ["outstanding_message"]
        tick(api, clock, 1)
        assert statuses(database) == ["failed", "pending"]
    assert "error-canary" not in caplog.text


def test_a_claim_leaves_a_message_that_is_stored_and_not_yet_recorded(
    world, tmp_path, clock, monkeypatch
):
    database, _, _ = world
    real = wake_rules._queued

    def between(*args):
        # The claim's own database work would wait for this transaction, so look at its first step.
        assert wake_rules._waiting(args[0], "demo", {args[2]}) == []
        assert len(wake_rules._waiting(args[0], "demo", ())) == 1
        return real(*args)

    monkeypatch.setattr(wake_rules, "_queued", between)
    with client() as api:
        small(api, tmp_path, clock, "a-1")
    assert (statuses(database), outcomes(database)) == (["pending"], ["queued"])


def test_a_claim_that_lost_its_binding_leaves_the_new_conductors_message(world, tmp_path, clock):
    """The caller is checked again under the lock: it may have been replaced while it waited."""
    database, _, _ = world
    with client() as api:
        small(api, tmp_path, clock, "a-1")
        settings = wake_rules.WakeSettings("on", message=True)
        arguments = {"max_heavy": 2, "sending": (), "now": clock[0]}
        assert wake_rules.make_way(database, "demo", settings, caller_id="0ddba115", **arguments)
        assert statuses(database) == ["pending"]
        assert wake_rules.make_way(database, "demo", settings, caller_id=CONDUCTOR, **arguments)
        assert statuses(database) == ["failed"]


def test_items_that_do_not_fit_the_line_are_not_sent_and_not_counted(world, tmp_path, clock, cao):
    database, _, _ = world
    configure(cao[1], SENDING | {"max_items": 10}, mcp=True)
    names = [f"{number}-" + "k" * 40 for number in range(9)]
    with client() as api:
        small(api, tmp_path, clock, *names, title="t" * 90)
        line = inbox(database)[0][4].split("\n")[0]
        shown = named(line)
        assert len(line) <= 600 and 0 < len(shown) < 9
        assert [counts(database, name)[0] for name in names] == [
            int(name in shown) for name in names
        ]


def test_withdraw_says_so_when_the_typing_was_first(world, tmp_path, clock, monkeypatch):
    database, _, _ = world

    def late(message_id, note):
        typed(database)
        return False

    monkeypatch.setattr(db_client, "withdraw_pending_message", late)
    with client() as api:
        small(api, tmp_path, clock, "a-1")
        assert api.post(WITHDRAW).json() == {"withdrawn": False, "wake_id": None}


def test_withdraw_waits_for_a_refresh_and_then_says_that_it_is_busy(
    world, tmp_path, clock, monkeypatch
):
    from cli_agent_orchestrator.services.backlog import refresh as runtime

    database, engines, _ = world
    monkeypatch.setattr(runtime, "REFRESH_WAIT_SECONDS", 0.05)
    with client() as api:
        small(api, tmp_path, clock, "a-1")
        with engine(engines)._lock("demo"):
            assert api.post(WITHDRAW).status_code == 409
        assert statuses(database) == ["pending"]
        assert api.post(WITHDRAW).json()["withdrawn"] is True


def test_a_message_goes_when_the_hook_handed_over_its_item_while_messages_were_off(
    world, tmp_path, clock, cao
):
    database, _, _ = world
    with client() as api:
        small(api, tmp_path, clock, "a-1")
    configure(cao[1], ON, mcp=True)
    with client() as api:
        tick(api, clock, SPACING)
        assert keys(claimed(api)) == ["a-1"]
        handed = clock[0]
        assert statuses(database) == ["pending"]
    configure(cao[1], SENDING, mcp=True)
    with client() as api:
        tick(api, clock, 60)
        assert (statuses(database), outcomes(database)) == (["failed"], ["withdrawn"])
        # Only the message's own wake is given back.
        assert counts(database, "a-1")[:3] == (1, handed, "stop_hook")


@pytest.mark.parametrize("arrived", [False, True])
def test_a_claim_spaces_the_items_of_a_message_from_before_messages_went_off(
    world, tmp_path, clock, cao, arrived
):
    """Nothing follows or takes back that message any more, so the hook must not hand it over too."""
    database, _, _ = world
    with client() as api:
        small(api, tmp_path, clock, "a-1")
    if arrived:
        typed(database)
    configure(cao[1], ON, mcp=True)
    with client() as api:
        ready(api, "b-1")
        tick(api, clock, 60)
        assert outcomes(database) == ["queued"]
        assert decisions(api) == {"a-1": "spacing", "b-1": "would_wake"}
        assert keys(claimed(api)) == ["b-1"]
        tick(api, clock, SPACING - 60)
        assert keys(claimed(api, key="stop-2")) == ["a-1"]


@pytest.mark.parametrize("limit", [1, 2])
def test_an_item_whose_last_wakes_all_failed_is_shown_to_you(world, tmp_path, clock, cao, limit):
    """The episode limit can come before the third failure, so `wake_failing` never does."""
    database, _, _ = world
    configure(cao[1], SENDING | {"max_per_episode": limit}, mcp=True)
    with client() as api:
        small(api, tmp_path, clock, "a-1")
        for _ in range(limit):
            mark(database, MessageStatus.FAILED)
            tick(api, clock, 5)
            tick(api, clock, SPACING)
        tick(api, clock, SPACING)
        assert outcomes(database) == ["failed"] * limit
        (row,) = needs(api)
        assert (row["reason"], row["key"]) == ("late", "a-1")


# ------------------------------------------------------------------ after a dead conductor


def fail_until_paused(api, database, clock):
    for _ in range(3):
        mark(database, MessageStatus.FAILED)
        tick(api, clock, 5)
        tick(api, clock, SPACING)
    assert path_state(database)[:2] == ("failing", 3)


def rebind(api, tmp_path):
    end_launch(CONDUCTOR)
    terminal("c0c0c0c0", "cao-next", profile="cao_conductor", cwd=str(tmp_path))
    assert conductor_put(api, {"terminal_id": "c0c0c0c0"}).status_code == 202


@pytest.mark.parametrize("path", ["message", "hook"])
def test_items_no_message_reached_the_old_conductor_with_go_to_the_next_one(
    world, tmp_path, clock, path
):
    """Three failures use up the item's wakes, and the next conductor has seen none of them."""
    database, _, _ = world
    with client() as api:
        small(api, tmp_path, clock, "a-1")
        fail_until_paused(api, database, clock)
        assert decisions(api) == {"a-1": "episode_cap"}
        rebind(api, tmp_path)
        if path == "hook":
            tick(api, clock, 5)
            typed_or_waiting = [row for row in inbox(database) if row[2] == "pending"]
            assert [row[1] for row in typed_or_waiting] == ["c0c0c0c0"]
            (item,) = claimed(api, caller="c0c0c0c0")["items"]
            assert item["wake_count"] == 1
        else:
            tick(api, clock, 5)
            assert inbox(database)[-1][1:3] == ("c0c0c0c0", "pending")
        assert counts(database, "a-1")[0] == 1
        assert path_state(database) == ("ok", 0, 0)


def test_the_longest_slug_and_the_command_fit_the_message(world, tmp_path, clock, monkeypatch):
    slug = "s" * 64
    item = SimpleNamespace(key="k" * 128, weight="heavy", title="t" * 90)
    shown = wake_rules._fitting(slug, [item] * 10)
    line = wake_rules._line(
        slug, "f" * 32, [wake_rules._entry(i.key, i.weight, i.title) for i in shown], 0
    )
    assert shown and len(line) <= wake_rules.MAX_LINE


def test_a_failing_path_is_tried_again_once_an_hour_and_heals(world, tmp_path, clock):
    """A conductor without the hook has no other way back."""
    database, _, _ = world
    with client() as api:
        small(api, tmp_path, clock, "a-1")
        for _ in range(3):
            mark(database, MessageStatus.FAILED)
            tick(api, clock, 5)
            failed = clock[0]
            if path_state(database)[0] == "ok":
                tick(api, clock, SPACING)
        # Its own limit is used up, so only other work can be the try.
        ready(api, "b-1")
        clock[0] = failed + 3_599 * SECOND
        refresh(api)
        assert statuses(database) == ["failed"] * 3
        assert preview(api)["workplace_gate"] == "wake_failing"
        tick(api, clock, 1)
        assert statuses(database) == ["failed"] * 3 + ["pending"]
        assert named(inbox(database)[-1][4]) == ["b-1"]
        # Still shown to you while the try waits, and only one waits.
        tick(api, clock, 300)
        assert preview(api)["workplace_gate"] == "wake_failing"
        assert "wake_failing" in [reason for reason, _ in reasons(api)]
        mark(database, MessageStatus.FAILED)
        tick(api, clock, 5)
        assert path_state(database)[:2] == ("failing", 4)
        failed = clock[0]
        clock[0] = failed + 3_599 * SECOND
        refresh(api)
        assert len(inbox(database)) == 4
        tick(api, clock, 1)
        typed(database)
        settle(api, clock)
        assert path_state(database) == ("ok", 0, 0)
        assert "wake_failing" not in [reason for reason, _ in reasons(api)]


def test_wakes_that_failed_still_count_for_the_same_launch(world, tmp_path, clock):
    """They may have been typed, so the item's limit holds for the conductor that may have them."""
    database, _, _ = world
    with client() as api:
        small(api, tmp_path, clock, "a-1")
        fail_until_paused(api, database, clock)
        for _ in range(5):
            tick(api, clock, 3_600)
        assert counts(database, "a-1")[0] == 3 and len(inbox(database)) == 3


def test_an_item_used_up_by_gone_terminals_goes_to_the_next_conductor(world, tmp_path, clock):
    """`orphaned` says as little to the next launch as `failed` does."""
    database, _, _ = world
    with client() as api:
        small(api, tmp_path, clock, "a-1")
        rebind(api, tmp_path)
        drop_row(database, CONDUCTOR)
        mark(database, MessageStatus.FAILED)
        tick(api, clock, 5)
        assert outcomes(database)[0] == "orphaned"
        tick(api, clock, SPACING)
        assert counts(database, "a-1")[0] == 1


def test_the_hourly_try_stays_while_the_conductor_is_busy(world, tmp_path, clock):
    """Replaced every half hour, it would be 47 messages in a day instead of one."""
    database, _, _ = world
    with client() as api:
        small(api, tmp_path, clock, "a-1")
        fail_until_paused(api, database, clock)
        ready(api, "b-1")
        for _ in range(48):
            tick(api, clock, SPACING)
        assert statuses(database) == ["failed"] * 3 + ["pending"]
        assert path_state(database) == ("failing", 3, 0)
        typed(database)
        settle(api, clock)
        assert path_state(database) == ("ok", 0, 0)


def test_no_try_goes_out_when_no_item_has_room_and_you_are_told(world, tmp_path, clock):
    """A failed message may have been typed, so nothing goes past the limit on one launch."""
    database, _, _ = world
    with client() as api:
        small(api, tmp_path, clock, "a-1")
        fail_until_paused(api, database, clock)
        for _ in range(24):
            tick(api, clock, 3_600)
        assert len(inbox(database)) == 3 and claimed(api)["items"] == []
        assert decisions(api) == {"a-1": "episode_cap"}
        assert reasons(api) == [("wake_failing", None), ("late", "a-1")]
        ready(api, "b-1")
        tick(api, clock, 5)
        assert waiting(database) == [["b-1"]]


@pytest.mark.parametrize("more", ["nothing_new", "new_work_each_time"])
@pytest.mark.parametrize("outcome", ["failed", "lost"])
def test_after_a_night_of_failed_tries_new_work_is_sent_claimed_and_shown(
    world, tmp_path, clock, monkeypatch, outcome, more
):
    """An event can't say more than ten wakes, and no number of failures may stop the passes.

    ``lost`` is a crash between recording and storing, each time.
    """
    database, _, _ = world
    with client() as api:
        with monkeypatch.context() as patch:
            if outcome == "lost":
                crash(patch, "before_store")
            small(api, tmp_path, clock, "a-1")
            for hour in range(14):
                if waiting(database):
                    mark(database, MessageStatus.FAILED)
                tick(api, clock, 5)
                if more == "new_work_each_time":
                    ready(api, f"f-{hour}")
                tick(api, clock, 3_600)
            tries = outcomes(database).count(outcome)
            assert tries == 3 if more == "nothing_new" else tries > 10
            assert ("late", "a-1") in reasons(api)
        if waiting(database):
            mark(database, MessageStatus.FAILED)
        tick(api, clock, 5)
        # The same launch works again.
        ready(api, "b-1", priority=9)
        tick(api, clock, 3_600)
        assert "b-1" in waiting(database)[0]
        typed(database)
        settle(api, clock)
        assert path_state(database) == ("ok", 0, 0)
        ready(api, "c-1", priority=9)
        tick(api, clock, 5)
        clock[0] += 300 * SECOND
        assert "c-1" in keys(claimed(api))
        assert {"a-1", "b-1", "c-1"} <= set(decisions(api))
        skips = [payload["skip_reason"] for _, _, payload in wake_events(database, "wake_skipped")]
        assert "pass_error" not in skips
        assert rows(database, "SELECT MAX(wake_count) FROM backlog_wake_episodes")[0][0] <= 3


@pytest.mark.parametrize("path", ["message", "hook"])
def test_a_stored_number_out_of_range_never_stops_the_passes(world, tmp_path, clock, path):
    """The event goes without that number; the wake, the claim and the late mark happen."""
    database, _, _ = world
    with client() as api:
        small(api, tmp_path, clock, "a-1", "b-1")
        typed(database)
        settle(api, clock)
        execute(
            database,
            """UPDATE backlog_wake_episodes SET last_wake_at=NULL, wake_count=CASE
               WHEN item_id=(SELECT item_id FROM backlog_items WHERE item_key='a-1')
               THEN 99 ELSE -5 END""",
        )
        execute(database, "UPDATE backlog_projection SET ready_since=-1 WHERE ready_since>0")
        clock[0] += 300 * SECOND
        if path == "hook":
            assert keys(claimed(api)) == ["b-1"]
        refresh(api)
        assert waiting(database) == ([["b-1"]] if path == "message" else [])
        assert ("late", "a-1") in reasons(api)
        last = [payload for _, _, payload in wake_events(database, "wake_item")][-1]
        assert last["path"] == ("message" if path == "message" else "stop_hook")
        assert "wake_count" not in last
        skips = [payload["skip_reason"] for _, _, payload in wake_events(database, "wake_skipped")]
        assert "pass_error" not in skips


def test_only_a_number_out_of_range_is_left_out_of_an_event(world, tmp_path, clock, caplog):
    database, _, _ = world
    with client() as api:
        small(api, tmp_path, clock)
    with connect(database, "write") as connection:
        fields = {"wake_id": "0" * 32, "path": "message", "mirror": False}
        history.record(connection, "demo", 1, "wake_item", wake_count=11, **fields)
        with pytest.raises(ValueError):
            history.record(connection, "demo", 1, "wake_item", wake_count="canary", **fields)
        with pytest.raises(ValueError):
            fields["path"] = "canary"
            history.record(connection, "demo", 1, "wake_item", wake_count=11, **fields)
    assert "wake_item" in caplog.text and "wake_count" in caplog.text
    assert "canary" not in caplog.text


def test_the_hour_holds_after_the_clock_steps_back(world, tmp_path, clock):
    """A try that lies in the future now must not hide the newer ones."""
    database, _, _ = world
    with client() as api:
        small(api, tmp_path, clock, "a-1")
        fail_until_paused(api, database, clock)
        ready(api, "n-0")
        tick(api, clock, SPACING)
        clock[0] -= 7_200 * SECOND
        before = len(outcomes(database))
        for step in range(60):
            submit(api, "park", key=f"n-{step}", reason="Later")
            ready(api, f"n-{step + 1}")
            tick(api, clock, 300)
        found = rows(database, "SELECT created_at FROM backlog_wakes ORDER BY rowid")
        times = [at for (at,) in found][before:]
        assert len(times) >= 2
        assert all(later - at >= 3_600 * SECOND for at, later in zip(times, times[1:]))


def test_a_try_that_was_taken_back_is_not_followed_by_another_within_the_hour(
    world, tmp_path, clock
):
    database, _, _ = world
    with client() as api:
        small(api, tmp_path, clock, "a-1")
        fail_until_paused(api, database, clock)
        ready(api, "b-1")
        tick(api, clock, SPACING)
        tried = clock[0]
        submit(api, "park", key="b-1", reason="Later")
        ready(api, "c-1")
        refresh(api)
        assert outcomes(database)[-1] == "withdrawn"
        clock[0] = tried + 3_599 * SECOND
        refresh(api)
        assert "pending" not in statuses(database)
        tick(api, clock, 1)
        assert waiting(database) == [["c-1"]]


# ------------------------------------------------------------------ one conductor, two workplaces

OTHER = "/backlog/workplaces/other"


def both(api, clock, seconds=0):
    clock[0] += seconds * SECOND
    for base in (WORKPLACE, OTHER):
        assert api.post(f"{base}/refresh").status_code == 200


def second_workplace(api, tmp_path, *items):
    """Another workplace with the same conductor and ready items of its own."""
    root = tmp_path / "other"
    root.mkdir()
    register(api, root, slug="other")
    headers = {"Idempotency-Key": "bind-other"}
    bound = api.put(f"{OTHER}/conductor", json={"terminal_id": CONDUCTOR}, headers=headers)
    assert bound.status_code == 202, bound.text
    for key in items:
        submit(api, "add", key=key, title=key, check=ARTIFACT, path=OTHER)
        submit(api, "approve", key=key, path=OTHER)


def waiting(database):
    return [named(row[4]) for row in inbox(database) if row[2] == "pending"]


def test_one_conductor_of_two_workplaces_has_one_message_waiting(world, tmp_path, clock):
    database, _, _ = world
    with client() as api:
        small(api, tmp_path, clock, "a-1")
        second_workplace(api, tmp_path, "z-1")
        both(api, clock)
        assert waiting(database) == [["a-1"]]
        shown = api.get("/backlog/status", params={"workplace": "other"}).json()["wake"]
        assert (shown["workplace_gate"], shown["outstanding"]) == ("outstanding_message", None)
        # Typed: the other workplace is next, even if this one is never refreshed again.
        typed(database)
        clock[0] += SETTLE * SECOND
        assert api.post(f"{OTHER}/refresh").status_code == 200
        assert waiting(database) == [["z-1"]]
        assert statuses(database) == ["delivered", "pending"]


def test_two_workplaces_take_turns_and_every_item_is_shown(world, tmp_path, clock):
    database, _, _ = world
    first, second = [f"a-{n}" for n in range(6)], [f"z-{n}" for n in range(6)]
    with client() as api:
        small(api, tmp_path, clock, *first)
        second_workplace(api, tmp_path, *second)
        order = []
        for _ in range(12):
            both(api, clock, 300)
            assert len(waiting(database)) <= 1
            order += waiting(database)
            execute(database, "UPDATE inbox SET status='delivered'")
            both(api, clock, SETTLE)
        assert {key for keys in order[:4] for key in keys} == {*first, *second}


def test_the_hook_of_one_workplace_works_while_the_others_message_is_stuck(world, tmp_path, clock):
    database, _, _ = world
    with client() as api:
        small(api, tmp_path, clock, "a-1")
        second_workplace(api, tmp_path, "z-1")
        both(api, clock)
        for _ in range(5):
            both(api, clock, SPACING)
        assert waiting(database) == [["a-1"]]
        assert keys(claimed(api, base=OTHER)) == ["z-1"]
        assert waiting(database) == [["a-1"]]


def test_a_message_of_the_other_workplace_that_is_being_stored_counts(
    world, tmp_path, clock, monkeypatch
):
    """Recorded and not in the inbox yet; after a crash it holds the other one back briefly."""
    database, _, _ = world
    with client() as api:
        with monkeypatch.context() as patch:
            crash(patch, "before_store")
            small(api, tmp_path, clock, "a-1")
        second_workplace(api, tmp_path, "z-1")
        for seconds in (0, SETTLE - 1):
            clock[0] += seconds * SECOND
            assert api.post(f"{OTHER}/refresh").status_code == 200
            assert inbox(database) == []
        clock[0] += SECOND
        assert api.post(f"{OTHER}/refresh").status_code == 200
        assert waiting(database) == [["z-1"]]


def test_two_conductors_do_not_hold_each_other_back(world, tmp_path, clock):
    database, _, _ = world
    with client() as api:
        small(api, tmp_path, clock, "a-1")
        second_workplace(api, tmp_path, "z-1")
        terminal("c0c0c0c0", "cao-next", profile="cao_conductor", cwd=str(tmp_path / "other"))
        body = {"terminal_id": "c0c0c0c0"}
        headers = {"Idempotency-Key": "rebind-other"}
        assert api.put(f"{OTHER}/conductor", json=body, headers=headers).status_code == 202
        both(api, clock)
        assert waiting(database) == [["a-1"], ["z-1"]]


def test_the_next_conductor_keeps_the_wakes_that_were_seen(world, tmp_path, clock):
    database, _, _ = world
    with client() as api:
        small(api, tmp_path, clock, "a-1")
        typed(database)
        settle(api, clock)
        tick(api, clock, SPACING)
        mark(database, MessageStatus.FAILED)
        tick(api, clock, 5)
        assert counts(database, "a-1")[0] == 2
        rebind(api, tmp_path)
        tick(api, clock, 5)
        # The one that was typed stays; the one that failed is given back.
        assert counts(database, "a-1")[0] == 1
        tick(api, clock, SPACING)
        assert counts(database, "a-1")[0] == 2


def test_the_next_conductor_counts_only_the_items_open_episode(world, tmp_path, clock):
    database, _, _ = world
    with client() as api:
        small(api, tmp_path, clock, "a-1")
        typed(database)
        settle(api, clock)
        submit(api, "park", key="a-1", reason="Later")
        tick(api, clock, 5)
        submit(api, "unpark", key="a-1")
        tick(api, clock, SPACING)
        mark(database, MessageStatus.FAILED)
        tick(api, clock, 5)
        assert (outcomes(database), counts(database, "a-1")[0]) == (["pasted", "failed"], 1)
        rebind(api, tmp_path)
        tick(api, clock, 5)
        assert counts(database, "a-1")[0] == 0


def test_an_old_message_that_fails_after_the_rebind_is_given_back_too(world, tmp_path, clock):
    database, _, _ = world
    with client() as api:
        small(api, tmp_path, clock, "a-1")
        typed(database)
        refresh(api)
        rebind(api, tmp_path)
        mark(database, MessageStatus.FAILED)
        tick(api, clock, 5)
        assert outcomes(database) == ["failed"]
        assert counts(database, "a-1")[0] == 0


def test_a_wake_that_a_crash_lost_does_not_count_for_the_next_conductor(
    world, tmp_path, clock, monkeypatch
):
    database, _, _ = world
    with monkeypatch.context() as patch, client() as api:
        crash(patch, "before_store")
        small(api, tmp_path, clock, "a-1")
    with client() as api:
        tick(api, clock, 5)
        assert (outcomes(database), counts(database, "a-1")[0]) == (["lost"], 1)
        rebind(api, tmp_path)
        tick(api, clock, 5)
        assert counts(database, "a-1")[0] == 0
