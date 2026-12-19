"""``ChatGateway`` interface: a minimal fake drives ``Relays`` through every transition.

The fake implements the six abstract methods with in-memory dicts. No Kiro Crew
env vars, no opener, no HTTP — proving that ``Relays`` depends only on the interface.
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
        self._available = True
        self.fail: Dict[str, int] = {}

    def available(self) -> bool:
        self.calls.append("available")
        return self._available

    def create_slot(self, name: str, title: str) -> str:
        self.calls.append(f"create_slot:{name}")
        if not self._available:
            raise ShelfError("gateway_unavailable", "unavailable")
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
    ops = [c for c in rig.gw.calls if not c.startswith("available")]
    assert len(ops) == 3
    assert ops[0].startswith("create_slot:")
    assert ops[1].startswith("set_mode:") and ":normal" in ops[1]
    assert ops[2].startswith("post_message:")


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


# ------------------------------------------------------------------ create_slot failure cleanup
def test_create_slot_failure_leaves_no_record(rig: FakeGatewayRig) -> None:
    rig.gw.fail["create_slot"] = 1
    with pytest.raises(ShelfError):
        rig.attach()
    assert rig.gw.slots == {}
    assert rig.relays.list()["relays"] == []


def test_set_mode_failure_deletes_slot_and_leaves_no_record(rig: FakeGatewayRig) -> None:
    rig.gw.fail["set_mode"] = 1
    with pytest.raises(ShelfError):
        rig.attach()
    assert rig.gw.slots == {}
    assert rig.relays.list()["relays"] == []


# ------------------------------------------------------------------ unavailable gateway
def test_unavailable_gateway_refuses_attach(rig: FakeGatewayRig) -> None:
    rig.gw._available = False
    with pytest.raises(ShelfError) as err:
        rig.attach()
    assert err.value.code == "gateway_unavailable"
    assert rig.relays.list()["relays"] == []


# ------------------------------------------------------------------ persistence across restart
def test_relay_survives_restart(rig: FakeGatewayRig) -> None:
    out = rig.attach()
    again = rig._make_relays()
    listed = again.list()["relays"]
    assert len(listed) == 1
    assert listed[0]["relay_id"] == out["relay_id"]
    assert listed[0]["state"] == "active"
