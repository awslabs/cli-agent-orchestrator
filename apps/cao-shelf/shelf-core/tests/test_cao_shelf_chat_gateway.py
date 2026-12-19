"""``ChatGateway`` interface: a minimal fake drives ``Relays`` through most transitions.

The fake implements the five abstract methods with in-memory dicts. No Kiro Crew
env vars, no opener, no HTTP — proving that ``Relays`` depends only on the interface.

Transitions covered: attach, end (with message, with delete, chat gone), take over,
orphaned (session gone), chat gone (slot_rows not_found), create_slot failure rollback,
set_mode failure rollback, post_message failure at attach rollback, conductor change
(needs_reattach), and persistence across restart.

Not reachable through the ``ChatGateway`` interface alone: ``_conductor_moved`` (the
static row-comparison path at relays.py ~771-784, which only fires when the check
*thread* reads the CAO session independently of the gateway calls).
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Dict, List

import pytest
from cao_shelf.errors import ShelfError
from cao_shelf.gateway import SLOT_ROWS_LIMIT, ChatGateway, GatewayClient
from cao_shelf.relays import Relays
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
        self.slots[slot]["messages"].append({"role": "user", "content": text})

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
            raise ShelfError("gateway_refused", "refused")
        if slot not in self.slots:
            raise ShelfError("not_found", "no such slot")
        return list(self.slots[slot]["messages"][-limit:])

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
    rig.relays.check(force=True)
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
