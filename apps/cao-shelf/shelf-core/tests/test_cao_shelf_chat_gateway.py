"""``ChatGateway`` interface: a minimal fake drives ``Relays`` through the transitions below.

The fake implements the five abstract methods with in-memory dicts. No Kiro Crew
env vars, no opener, no HTTP — proving that ``Relays`` depends only on the interface.

Transitions covered: attach, end (with message, with delete, chat gone, delete failure),
take over, orphaned (session gone), chat gone (slot_rows not_found), create_slot failure
rollback, set_mode failure rollback, post_message failure at attach rollback, conductor
change (needs_reattach via ``reconcile_views`` → ``_conductor_moved``, reached through
``warm(1)`` which calls ``poller.tick()`` → ``_tell_relays``), startup cleanup (drop
attaching records and their slots, today's drop-on-failure characterised), gateway_unavailable stop
(``_check_slots`` breaks, later relays unchecked), persistence across restart, and
``not_relayed`` propagation through ``Relays.check()`` (row-contract tests call
``analyse_rows`` directly; this test drives the full path via ``_check_slots``).
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Dict, List

import pytest
from cao_shelf.errors import ShelfError
from cao_shelf.gateway import SLOT_ROWS_LIMIT, ChatGateway, GatewayClient
from cao_shelf.relays import Relays, analyse_rows
from cao_shelf_support import (
    RELAY_CONDUCTOR,
    RELAY_HELPER,
    RELAY_SESSION,
    ActionsRig,
    clock_of,
)


class FakeChatGateway(ChatGateway):
    """Minimal in-memory ``ChatGateway`` with no Kiro Crew specifics."""

    def __init__(self) -> None:
        self.slots: Dict[str, Dict[str, Any]] = {}
        self.calls: List[str] = []
        self.fail: Dict[str, int] = {}
        self.fail_code: Dict[str, str] = {}
        self._mid_counter = 0

    def create_slot(self, name: str, title: str) -> str:
        self.calls.append(f"create_slot:{name}")
        if "create_slot" in self.fail:
            raise ShelfError("gateway_refused", "refused")
        key = name
        self.slots[key] = {"title": title, "mode": None, "messages": []}
        return key

    def set_mode(self, slot: str, mode: str) -> None:
        self.calls.append(f"set_mode:{slot}:{mode}")
        if "set_mode" in self.fail:
            raise ShelfError("gateway_refused", "refused")
        if slot not in self.slots:
            raise ShelfError("not_found", "no such slot")
        self.slots[slot]["mode"] = mode

    def post_message(self, slot: str, text: str) -> None:
        self.calls.append(f"post_message:{slot}")
        if "post_message" in self.fail:
            raise ShelfError("gateway_refused", "refused")
        if slot not in self.slots:
            raise ShelfError("not_found", "no such slot")
        self._mid_counter += 1
        mid = f"m{self._mid_counter}"
        self.slots[slot]["messages"].append(
            {"role": "user", "content": text, "meta": {"turnActor": "app", "mid": mid}}
        )

    def delete_slot(self, slot: str) -> bool:
        self.calls.append(f"delete_slot:{slot}")
        if "delete_slot" in self.fail:
            raise ShelfError("gateway_refused", "refused")
        if slot not in self.slots:
            return False
        del self.slots[slot]
        return True

    def slot_rows(self, slot: str, limit: int = SLOT_ROWS_LIMIT) -> List[Dict[str, Any]]:
        self.calls.append(f"slot_rows:{slot}")
        if "slot_rows" in self.fail:
            raise ShelfError(self.fail_code.get("slot_rows", "gateway_refused"), "refused")
        if slot not in self.slots:
            raise ShelfError("not_found", "no such slot")
        return list(self.slots[slot]["messages"][-limit:])

    def add_rows(self, slot: str, *rows: Dict[str, Any]) -> None:
        self.slots[slot]["messages"].extend(rows)

    def messages(self, slot: str) -> List[str]:
        return [str(m["content"]) for m in self.slots[slot]["messages"] if m["role"] == "user"]


class FakeGatewayRig(ActionsRig):
    """Like ``RelayRig`` but backed by ``FakeChatGateway`` instead of Kiro Crew fakes."""

    def __init__(self, tmp: Path, day: str = "busy") -> None:
        super().__init__(tmp, day)
        when = clock_of(day).strftime("%Y-%m-%dT%H:%M:%S.000000Z")
        self.cao.add_session(
            RELAY_SESSION,
            [
                (RELAY_CONDUCTOR, "idle", when, None),
                (RELAY_HELPER, "idle", when, RELAY_CONDUCTOR),
            ],
        )
        self.gw = FakeChatGateway()
        self.data = tmp / "data"
        self.data.mkdir(exist_ok=True)
        self.relays = self._make_relays()

    def _make_relays(self) -> Relays:
        return Relays(
            self.data / "relays.json",
            self.actions,
            self.poller,
            lambda: self.settings,
            self.gw,
            clock=lambda: self.now,
        )

    def attach(self, session: str = RELAY_SESSION, **extra: Any) -> Dict[str, Any]:
        return self.relays.create({"session": session, "acknowledge_risk": True, **extra})


@pytest.fixture()
def rig(tmp_path: Path) -> FakeGatewayRig:
    return FakeGatewayRig(tmp_path).warm()  # type: ignore[return-value]


# ------------------------------------------------------------------ interface check
def test_gateway_client_is_a_chat_gateway() -> None:
    assert issubclass(GatewayClient, ChatGateway)


def test_fake_chat_gateway_is_a_chat_gateway() -> None:
    assert isinstance(FakeChatGateway(), ChatGateway)


# ------------------------------------------------------------------ attach
def test_attach_through_chat_gateway_creates_slot_and_posts_setup(rig: FakeGatewayRig) -> None:
    out = rig.attach()
    assert out["state"] == "active"
    assert out["session"] == RELAY_SESSION
    assert out["conductor_id"] == RELAY_CONDUCTOR
    slot = rig.gw.slots[out["slot_key"]]
    assert slot["title"] == f"Remote control: {RELAY_SESSION}"
    assert slot["mode"] == "normal"
    setup = rig.gw.messages(out["slot_key"])
    assert len(setup) == 1
    assert f"session: {RELAY_SESSION}" in setup[0]
    assert f"relay_id: {out['relay_id']}" in setup[0]


def test_attach_calls_create_set_mode_post_in_order(rig: FakeGatewayRig) -> None:
    rig.attach()
    assert len(rig.gw.calls) == 3
    assert rig.gw.calls[0].startswith("create_slot:")
    assert rig.gw.calls[1].startswith("set_mode:") and ":normal" in rig.gw.calls[1]
    assert rig.gw.calls[2].startswith("post_message:")


def test_second_attach_is_refused(rig: FakeGatewayRig) -> None:
    rig.attach()
    with pytest.raises(ShelfError) as err:
        rig.attach()
    assert err.value.code == "relay_exists"


# ------------------------------------------------------------------ end
def test_end_posts_relay_ended_message(rig: FakeGatewayRig) -> None:
    out = rig.attach()
    res = rig.relays.end(out["relay_id"], {})
    assert res["relay"]["state"] == "ended"
    assert res["relay"]["end_reason"] == "ended_by_owner"
    assert res["chat"] == "notified"
    msg = rig.gw.messages(out["slot_key"])[-1]
    assert msg.startswith("CAO Shelf relay ended")
    assert "reason: ended_by_owner" in msg


def test_end_with_delete_chat_removes_slot(rig: FakeGatewayRig) -> None:
    out = rig.attach()
    res = rig.relays.end(out["relay_id"], {"delete_chat": True})
    assert res["chat"] == "deleted"
    assert rig.gw.slots == {}


def test_end_when_chat_already_gone(rig: FakeGatewayRig) -> None:
    out = rig.attach()
    del rig.gw.slots[out["slot_key"]]
    res = rig.relays.end(out["relay_id"], {})
    assert res["relay"]["state"] == "ended"
    assert res["chat"] == "gone"


# ------------------------------------------------------------------ take over
def test_takeover_ends_old_relay_and_attaches_new(rig: FakeGatewayRig) -> None:
    old = rig.attach(label="laptop")
    new = rig.relays.takeover(old["relay_id"], {"acknowledge_risk": True, "label": "phone"})
    assert new["relay_id"] != old["relay_id"]
    assert new["state"] == "active"
    assert new["slot_key"] != old["slot_key"]
    states = {r["relay_id"]: r for r in rig.relays.list()["relays"]}
    assert states[old["relay_id"]]["state"] == "ended"
    assert states[old["relay_id"]]["end_reason"] == "taken_over"
    ended_msg = rig.gw.messages(old["slot_key"])[-1]
    assert "reason: taken_over" in ended_msg


# ------------------------------------------------------------------ orphaned (session gone)
def test_session_gone_marks_relay_orphaned(rig: FakeGatewayRig) -> None:
    out = rig.attach()
    rig.cao.handle("DELETE", f"/sessions/cao-{RELAY_SESSION}")
    rig.warm(1)
    listed = {r["relay_id"]: r for r in rig.relays.list()["relays"]}
    assert listed[out["relay_id"]]["state"] == "orphaned"
    assert listed[out["relay_id"]]["end_reason"] == "session_gone"


# ------------------------------------------------------------------ chat gone
def test_chat_gone_marks_relay_ended(rig: FakeGatewayRig) -> None:
    out = rig.attach()
    del rig.gw.slots[out["slot_key"]]
    rig.warm(1)
    rig.relays.check()
    rec = rig.relays.list()["relays"][0]
    assert rec["state"] == "ended"
    assert rec["end_reason"] == "chat_gone"


# ------------------------------------------------------------------ conductor change (needs_reattach)
def test_conductor_change_triggers_needs_reattach(rig: FakeGatewayRig) -> None:
    """Exercises ``reconcile_views`` → ``_conductor_moved`` (the poller tick path).

    The transition must happen in ``warm(1)`` alone, NOT through ``check()``.
    ``check()`` has its own ``_check_cao`` path that also detects conductor
    changes; calling both would mask a broken ``_conductor_moved``.
    """
    out = rig.attach()
    assert out["state"] == "active"
    new_conductor = "deadbeef"
    sess_name = f"cao-{RELAY_SESSION}"
    when = clock_of("busy").strftime("%Y-%m-%dT%H:%M:%S.000000Z")
    rig.cao.sessions[sess_name]["terminals"] = [
        {
            "id": new_conductor,
            "tmux_session": sess_name,
            "tmux_window": "conductor",
            "provider": "mock_cli",
            "agent_profile": "supervisor",
            "last_active": when,
            "pending_inbox_count": 0,
            "status": "idle",
        },
    ]
    rig.cao.terminals[new_conductor] = dict(
        rig.cao.sessions[sess_name]["terminals"][0],
        caller_id=None,
        name="conductor",
        session_name=sess_name,
    )
    rig.cao.terminals.pop(RELAY_CONDUCTOR, None)
    rig.cao.terminals.pop(RELAY_HELPER, None)
    rig.warm(1)
    rec = rig.relays.list()["relays"][0]
    assert rec["relay_id"] == out["relay_id"]
    assert rec["state"] == "needs_reattach"
    assert rec["end_reason"] == "conductor_changed"


# ------------------------------------------------------------------ post_message failure at attach
def test_post_message_failure_at_attach_rolls_back(rig: FakeGatewayRig) -> None:
    rig.gw.fail["post_message"] = 1
    with pytest.raises(ShelfError) as err:
        rig.attach()
    assert err.value.code == "gateway_refused"
    assert rig.gw.slots == {}, "slot should be deleted on rollback"
    records = rig.relays._records
    assert not any(
        r["session"] == RELAY_SESSION for r in records
    ), "attaching record should be removed on post_message failure"


# ------------------------------------------------------------------ create_slot failure cleanup
def test_create_slot_failure_leaves_no_record(rig: FakeGatewayRig) -> None:
    rig.gw.fail["create_slot"] = 1
    with pytest.raises(ShelfError):
        rig.attach()
    # The fake raises before storing, so slots is empty — but the real check is that
    # no attaching record leaked into _records (list() hides attaching records).
    assert not any(
        r["state"] == "attaching" for r in rig.relays._records
    ), "leaked attaching record after create_slot failure"
    assert not any(
        r["session"] == RELAY_SESSION for r in rig.relays._records
    ), "any record for the session should be removed on create_slot failure"
    assert rig.relays.list()["relays"] == []


def test_set_mode_failure_deletes_slot_and_leaves_no_record(rig: FakeGatewayRig) -> None:
    rig.gw.fail["set_mode"] = 1
    with pytest.raises(ShelfError):
        rig.attach()
    assert rig.gw.slots == {}, "slot should be deleted on set_mode rollback"
    # Assert on _records: list() hides attaching records, so it cannot catch a leaked one.
    assert not any(
        r["state"] == "attaching" for r in rig.relays._records
    ), "leaked attaching record after set_mode failure"
    assert not any(
        r["session"] == RELAY_SESSION for r in rig.relays._records
    ), "any record for the session should be removed on set_mode failure"
    assert rig.relays.list()["relays"] == []


# ------------------------------------------------------------------ persistence across restart
def test_relay_survives_restart(rig: FakeGatewayRig) -> None:
    out = rig.attach()
    again = rig._make_relays()
    listed = again.list()["relays"]
    assert len(listed) == 1
    assert listed[0]["relay_id"] == out["relay_id"]
    assert listed[0]["state"] == "active"


# ------------------------------------------------------------------ analyse_rows / not_relayed
def _owner(text: str, mid: str = "r1") -> Dict[str, Any]:
    return {"role": "user", "content": text, "meta": {"mid": mid}}


def _assistant(text: str) -> Dict[str, Any]:
    return {"role": "assistant", "content": text}


def _tool(title: str) -> Dict[str, Any]:
    return {"role": "tool", "content": f"✅ {title}", "meta": {"tool_call_id": "t1"}}


def test_forwarded_owner_turn_is_not_counted(rig: FakeGatewayRig) -> None:
    """An owner turn followed by a send_session_message tool call is not counted."""
    out = rig.attach()
    slot = out["slot_key"]
    rig.gw.add_rows(
        slot,
        _assistant("Remote control is ready"),
        _owner("what is 2+2?", mid="r2"),
        _tool("mcp__cao_ops__send_session_message"),
        _tool("mcp__cao_ops__get_terminal_status"),
        _assistant("--- BEGIN TEXT ..."),
        _owner("done", mid="r3"),
    )
    rows = rig.gw.slot_rows(slot)
    seen = analyse_rows(rows)
    assert seen.not_relayed == 0


def test_unforwarded_owner_turn_is_counted(rig: FakeGatewayRig) -> None:
    """An owner turn answered without any ops tool call is counted as not relayed."""
    out = rig.attach()
    slot = out["slot_key"]
    rig.gw.add_rows(
        slot,
        _assistant("Remote control is ready"),
        _owner("what is 2+2?", mid="r2"),
        _assistant("4"),
        _owner("done", mid="r3"),
    )
    rows = rig.gw.slot_rows(slot)
    seen = analyse_rows(rows)
    assert seen.not_relayed == 1


def test_app_posted_turn_is_never_counted(rig: FakeGatewayRig) -> None:
    """App-posted turns (setup, ended) carry meta.turnActor='app' and are never counted."""
    out = rig.attach()
    slot = out["slot_key"]
    rig.gw.add_rows(
        slot,
        _assistant("OK"),
        _owner("hello", mid="r2"),
        _assistant("hi"),
        _owner("done", mid="r3"),
    )
    rows = rig.gw.slot_rows(slot)
    setup_rows = [r for r in rows if r.get("meta", {}).get("turnActor") == "app"]
    assert len(setup_rows) >= 1, "post_message should store turnActor=app"
    seen = analyse_rows(rows)
    assert seen.not_relayed == 1, "r2 counts; r3 is not settled; the app setup turn never counts"


def test_unforwarded_turn_reaches_relay_summary_through_check(rig: FakeGatewayRig) -> None:
    """Drive ``not_relayed`` through ``Relays`` (not just ``analyse_rows``)."""
    out = rig.attach()
    slot = out["slot_key"]
    rig.gw.add_rows(
        slot,
        _assistant("Remote control is ready"),
        _owner("what is 2+2?", mid="r2"),
        _assistant("4"),
        _owner("done", mid="r3"),
    )
    rig.relays.check(force=True)
    listed = rig.relays.list()["relays"]
    rec = next(r for r in listed if r["relay_id"] == out["relay_id"])
    assert rec["not_relayed"] == 1, "unforwarded turn should reach the relay summary"


# ------------------------------------------------------------------ startup cleanup (F4)
def test_startup_drops_half_made_relay(rig: FakeGatewayRig) -> None:
    """``startup()`` drops attaching records and deletes their slot (relays.py:873-886)."""
    import json

    out = rig.attach()

    relays_path = rig.data / "relays.json"
    doc = json.loads(relays_path.read_text())
    half = dict(doc["relays"][0], state="attaching", relay_id="rc-aa00000000")
    half_slot = "half-slot"
    rig.gw.slots[half_slot] = {"title": "half", "mode": None, "messages": []}
    half["slot_key"] = half_slot
    doc["relays"].append(half)
    relays_path.write_text(json.dumps(doc))
    # Reload and call startup
    again = rig._make_relays()
    again.startup()
    # The attaching record should be gone and its slot deleted
    assert not any(r["state"] == "attaching" for r in again._records)
    assert half_slot not in rig.gw.slots, "startup should delete the half-made slot"
    # The active relay is still there
    listed = again.list()["relays"]
    assert any(r["relay_id"] == out["relay_id"] and r["state"] == "active" for r in listed)


def test_startup_drops_record_when_delete_fails_today(rig: FakeGatewayRig) -> None:
    """Today ``startup()`` drops the attaching record even when ``delete_slot`` fails
    (relays.py:877 removes it before the delete attempt at 879-883).  Change F
    (PROPOSAL.md §2.4) will move the record to ``cleanup_pending`` instead, and this
    assertion must change to ``r['state'] == 'cleanup_pending'``."""
    import json

    out = rig.attach()
    relays_path = rig.data / "relays.json"
    doc = json.loads(relays_path.read_text())
    half = dict(doc["relays"][0], state="attaching", relay_id="rc-bb00000000")
    half["slot_key"] = "doomed-slot"
    rig.gw.slots["doomed-slot"] = {"title": "doomed", "mode": None, "messages": []}
    doc["relays"].append(half)
    relays_path.write_text(json.dumps(doc))
    # Make delete_slot fail
    rig.gw.fail["delete_slot"] = 1
    again = rig._make_relays()
    again.startup()
    # The record for this specific relay id is gone (not just state != attaching)
    assert not any(
        r["relay_id"] == "rc-bb00000000" for r in again._records
    ), "relay rc-bb00000000 should be absent from _records"
    # The slot was NOT deleted (because delete_slot failed)
    assert "doomed-slot" in rig.gw.slots, "slot survives when delete_slot fails"
    # The active relay is unaffected
    listed = again.list()["relays"]
    assert any(r["relay_id"] == out["relay_id"] for r in listed)


# ------------------------------------------------------------------ end: delete_chat failure (F4)
def test_end_with_delete_chat_failure_returns_unreachable(rig: FakeGatewayRig) -> None:
    """``end(delete_chat=True)`` returns ``chat='unreachable'`` when delete_slot fails
    (relays.py:688-690)."""
    out = rig.attach()
    rig.gw.fail["delete_slot"] = 1
    res = rig.relays.end(out["relay_id"], {"delete_chat": True})
    assert res["chat"] == "unreachable"
    assert res["relay"]["state"] == "ended"
    # The slot still exists because delete failed
    assert out["slot_key"] in rig.gw.slots


# ------------------------------------------------------------------ check_slots: gateway_unavailable (F4)
def test_check_slots_stops_on_gateway_unavailable(rig: FakeGatewayRig) -> None:
    """``_check_slots`` breaks on ``gateway_unavailable``, leaving later relays unchecked
    (relays.py:846-847)."""
    # Create two relays for different sessions
    when = clock_of("busy").strftime("%Y-%m-%dT%H:%M:%S.000000Z")
    rig.cao.add_session("rc-second", [("beef0001", "idle", when, None)])
    out1 = rig.attach(session=RELAY_SESSION)
    out2 = rig.relays.create({"session": "rc-second", "acknowledge_risk": True})
    assert out2["state"] == "active"
    rig.gw.fail["slot_rows"] = 1
    rig.gw.fail_code["slot_rows"] = "gateway_unavailable"
    rig.gw.calls.clear()
    rig.relays.check()
    # Only one slot_rows call should have been made (break on gateway_unavailable)
    slot_rows_calls = [c for c in rig.gw.calls if c.startswith("slot_rows:")]
    assert (
        len(slot_rows_calls) == 1
    ), f"gateway_unavailable should stop checking; got {len(slot_rows_calls)} slot_rows calls"
    # Both relays should still be active (not ended)
    states = {r["relay_id"]: r["state"] for r in rig.relays.list()["relays"]}
    assert states[out1["relay_id"]] == "active"
    assert states[out2["relay_id"]] == "active"
