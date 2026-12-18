#!/usr/bin/env python3
"""Record a MOCK run of the hierarchical-factory example as an AG-UI trace (#1166).

What is REAL: the cao-server (private, loopback, its own CAO_HOME_DIR and tmux server), CAO's
ambient stream and run plane, the approval card and interrupt, the assign terminals and the
inbox message, and the MuJoCo factory floor (``simulation.World`` from
``examples/showcases/robotics/hierarchical-factory``, simple biped proxies, no model download).

What is MOCK: every agent. The supervisor and the three team managers are ``mock_cli``
terminals that run no model. THIS SCRIPT plays their decisions. The supervisor's CAO calls
follow ``factory_supervisor.md``: a permission prompt for robot motion, one ``assign`` per team
manager, and, when west blocks, one ``send_message`` to west's own manager to set its pace (no
``handoff``, no fifth seat). The managers' reports to the supervisor are not made: the
recorder reads the floor's measured state instead. The factory commands a real manager would
make (form_team, start_line, start_shipping, set_pace) run against the in-process World. No
factory MCP server is involved, so they are not AG-UI events: they go to a side log, aligned
by tool-call ordinal.

The ``send_message`` reaches the stream as ``CUSTOM cao.message_dispatched``, which the Dojo
leak rule refuses (L9), so it is taken out of the stream and kept in the side log's
``messages``; the recorder refuses to write unless it removed exactly one such frame per
message it logged, to the same receiver (``replay_output.split_dispatched``).

The recording goes through the unmodified CAO Dojo ``trace_scrub.normalise`` and is refused
by ``trace_leaks.check`` if any finding remains. Nothing in this folder re-implements either.

Run it with ``run.sh``, which sets the scratch directory, the loopback port and the timeout.
It never touches port 9889.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
from pathlib import Path
from typing import Any, Dict, List, Optional

WT = Path(
    os.environ.get("ROBOTICS_REPLAY_CHECKOUT") or Path(__file__).resolve().parents[5]
).resolve()
TOOLS = WT / "examples" / "ui" / "ag-ui" / "cao-dojo" / "tools"
FACTORY = WT / "examples" / "showcases" / "robotics" / "hierarchical-factory"
sys.path.insert(0, str(TOOLS))
sys.path.insert(0, str(FACTORY))

# Simple bipeds: no 18 MB download, no network.
os.environ["FACTORY_ROBOT_MODEL_DIR"] = tempfile.mkdtemp(prefix="no-robot-model.")

import record_trace as rt  # noqa: E402
import replay_lifecycle as lifecycle  # noqa: E402  (this directory; stdlib only)
import replay_output as output  # noqa: E402  (this directory; stdlib only)
import requests  # noqa: E402
import trace_scrub as ts  # noqa: E402
from simulation import Scene, World  # noqa: E402
from trace_leaks import check as leak_check  # noqa: E402
from trace_leaks import format_findings  # noqa: E402

CAPTURE = "robotics-mock"
PROFILE = "mock-factory-agent"
FORMATIONS = {"west": "queue", "middle": "columns", "east": "diamond"}
ROLE = {"west": "manufacturing", "middle": "assembly", "east": "shipping"}


class Driver:
    def __init__(self, base: str, listener: rt._StreamListener, server: rt._Server, work: Path):
        self.base, self.listener, self.server, self.work = base, listener, server, work
        self.run_records: List[Dict[str, Any]] = []  # (stream index, record)
        self.world = World(
            Scene.model_validate(json.loads((FACTORY / "factory.json").read_text())),
            allow_motion=False,
        )
        self.cmd_log: List[Dict[str, Any]] = []
        self.messages: List[Dict[str, Any]] = []
        self.message_receivers: List[str] = []  # terminal ids; private, never written
        self.tick_seconds = 0

    # --- stream helpers --------------------------------------------------------
    def calls(self, kind: str) -> int:
        return sum(1 for f in list(self.listener.frames) if f.get("type") == kind)

    def wait_calls(self, kind: str, n: int, what: str) -> None:
        rt._wait(what, 60.0, lambda: self.calls(kind) >= n, self.server.log)

    # --- CAO calls -------------------------------------------------------------
    def status(self, tid: str) -> str:
        return requests.get(f"{self.base}/terminals/{tid}", timeout=5).json().get("status")

    def wait_idle(self, tid: str) -> None:
        rt._wait(
            f"terminal {tid} idle",
            60.0,
            lambda: self.status(tid) in ("idle", "completed"),
            self.server.log,
        )

    def spawn(self, session: str, caller: str, kind: str, message: str) -> str:
        r = requests.post(
            f"{self.base}/sessions/{session}/terminals",
            params={
                "agent_profile": PROFILE,
                "provider": "mock_cli",
                "caller_id": caller,
                "defer_init": "true",
            },
            json={"initial_message": message, "initial_message_orchestration_type": kind},
            timeout=60,
        )
        if r.status_code >= 300:
            raise rt.RecorderError(f"{kind} failed {r.status_code} {r.text}")
        return r.json()["id"]

    def send_message(self, sender: str, receiver: str, to_zone: str, message: str) -> None:
        """The supervisor's ``send_message`` to a manager, as cao-mcp-server makes it. Logged
        in the side log; its ``cao.message_dispatched`` frame is awaited on the stream."""
        seen = sum(1 for f in list(self.listener.frames) if output.is_dispatched(f))
        r = requests.post(
            f"{self.base}/terminals/{receiver}/inbox/messages",
            params={"sender_id": sender, "message": message},
            timeout=60,
        )
        if r.status_code >= 300 or not r.json().get("success"):
            raise rt.RecorderError(f"send_message failed {r.status_code} {r.text}")
        self.message_receivers.append(receiver)
        self.messages.append(
            {
                "after_tool_calls": self.calls("TOOL_CALL_START"),
                "from": "supervisor",
                "to": to_zone,
                "tool": "send_message",
                "delivery": r.json().get("delivery"),
                "sim_seconds": self.tick_seconds,
            }
        )
        rt._wait(
            "send_message on the stream",
            60.0,
            lambda: sum(1 for f in list(self.listener.frames) if output.is_dispatched(f)) > seen,
            self.server.log,
        )

    def run_plane(self, rid: str, resume: Optional[list] = None) -> List[Dict[str, Any]]:
        at = len(self.listener.frames)
        body = rt.run_input(rid, resume)
        resp = requests.post(
            f"{self.base}/agui/v1/run",
            json=body,
            headers={"Accept": "text/event-stream"},
            timeout=(5, 60),
        )
        resp.raise_for_status()
        frames = rt.parse_sse_data(resp.text)
        for rec in rt._run_records(CAPTURE, rid, body, frames):
            self.run_records.append({"_at": at, "rec": rec})
        return frames

    # --- factory (the commands a real manager would send) ------------------------
    def factory(self, actor: str, op: str, *args: Any) -> Dict[str, Any]:
        result = getattr(self.world, op)(actor, *args)
        self.cmd_log.append(
            {
                "after_tool_calls": self.calls("TOOL_CALL_START"),
                "actor_zone": actor,
                "operation": op,
                "arguments": [a for a in args],
                "status": result.get("status"),
                "reason": result.get("reason"),
                "sim_seconds": self.tick_seconds,
            }
        )
        refused = output.rejected_command(actor, op, result)
        if refused:
            raise rt.RecorderError(refused)
        return result

    def run_sim(self, seconds: int) -> None:
        for _ in range(round(seconds / self.world.scene.step_seconds)):
            self.world.tick()
        self.tick_seconds += seconds


def scenario(d: Driver) -> None:
    base = d.base
    # 1. Supervisor terminal.
    made = requests.post(
        f"{base}/sessions",
        params={
            "agent_profile": PROFILE,
            "provider": "mock_cli",
            "session_name": "factory-floor",
            "working_directory": str(d.work),
        },
        timeout=60,
    )
    made.raise_for_status()
    sup = made.json()["id"]
    session = made.json()["session_name"]
    d.wait_idle(sup)

    # 2. The supervisor asks the operator to approve robot motion (the real example's
    #    allow_motion gate). A mock_cli permission prompt; CAO turns it into an
    #    approval_card + run-plane interrupt; the operator approves it.
    requests.post(
        f"{base}/terminals/{sup}/input",
        params={
            "message": rt.MOCK_PROMPT.replace(
                "Allow write to approved-by-dojo.txt?", "Allow factory robots to move?"
            )
        },
        timeout=30,
    ).raise_for_status()
    rt._wait(
        "supervisor waiting_user_answer",
        60.0,
        lambda: d.status(sup) == "waiting_user_answer",
        d.server.log,
    )
    rt._wait("approval card", 60.0, lambda: d.listener.pending_cards(sup), d.server.log)
    f1 = d.run_plane("robotics-run-1")
    interrupt = rt._only_interrupt(CAPTURE, f1)
    f2 = d.run_plane("robotics-run-2", [rt.resume_entry(interrupt["id"], True)])
    rt.check_run2(CAPTURE, rt._finished(f2))
    d.world.allow_motion = True  # what the operator's approval enables in the example
    d.wait_idle(sup)

    # 3. Layer 1 -> 2: the supervisor assigns the three team managers (async).
    n = d.calls("TOOL_CALL_START")
    managers: Dict[str, str] = {}
    for zone in ("east", "middle", "west"):  # downstream first, as the example does
        managers[zone] = d.spawn(session, sup, "assign", f"Team {zone}: form up for {ROLE[zone]}.")
        n += 1
        d.wait_calls("TOOL_CALL_START", n, f"assign {zone} announced")
        # Layer 2 -> 3: the manager forms its team.
        d.factory(zone, "form_team", "form-1", FORMATIONS[zone])
    d.run_sim(10)
    for zone in FORMATIONS:
        assert d.world.command(zone, "form-1")["status"] == "finished", zone

    # 4. The managers start the order (downstream first).
    d.factory("east", "start_shipping", "ship-1", 16, 2, ["spin", "turn", "run"])
    d.factory("middle", "start_line", "line-1", 16, 8)
    d.factory("west", "start_line", "line-1", 16, 2)

    # 5. Run the floor; when west blocks, the supervisor balances the line as
    #    factory_supervisor.md says: one send_message to west's own manager (no handoff),
    #    and that manager sets the new pace.
    balanced = False
    for _ in range(200):
        d.run_sim(1)
        if not balanced and d.world.team_status("west")["status"] == "blocked":
            balanced = True
            d.send_message(
                sup,
                managers["west"],
                "west",
                "Set your pace to 8 s with set_pace. Then wait until your team is done.",
            )
            d.factory("west", "set_pace", "pace-1", 8)
        if all(d.world.team_status(z)["status"] == "done" for z in FORMATIONS):
            break
    if not balanced:
        raise rt.RecorderError("west never blocked; the key moment of the example did not occur")
    state = d.world.observe()
    d.outcome = {z: t["status"] for z, t in state["teams"].items()}
    # The floor loop also ends when its 200 s run out. A trace of an order that did not finish
    # would be written and committed, and only the committed-file test would notice.
    unfinished = output.unfinished_teams(d.outcome, list(FORMATIONS))
    if unfinished:
        raise rt.RecorderError(
            "the factory order did not finish in 200 s: " + ", ".join(unfinished)
        )
    # 6. Let every receiver go idle, then shut the session down. Do not wait for
    # TOOL_CALL_END here: the ambient stream closes an assign call only when its
    # terminal or session is closed, so those records are teardown frames and cannot
    # arrive before the delete. All three TOOL_CALL_STARTs were already awaited above.
    for tid in list(managers.values()):
        d.wait_idle(tid)
    requests.delete(f"{base}/sessions/{session}", timeout=60)
    rt._wait(
        "sessions empty",
        60.0,
        lambda: requests.get(f"{base}/sessions", timeout=5).json() == [],
        d.server.log,
    )
    # The listener appends on a daemon thread: wait (bounded) for every TOOL_CALL_END and
    # SUBAGENT_FINISHED, all of which follow the teardown, rather than sleeping.
    _wait_closed(d, tuple(lifecycle.PAIRS), "closing tool-call and subagent records")


def _wait_closed(d: Driver, kinds: tuple, what: str) -> None:
    try:
        lifecycle.wait_until_closed(lambda: list(d.listener.frames), 60.0, what=what, kinds=kinds)
    except TimeoutError as exc:
        raise rt.RecorderError(f"{exc} (server log: {d.server.log})") from exc


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, required=True)
    ap.add_argument("--out", type=Path, required=True)
    ap.add_argument("--raw-out", type=Path, help="private scratch only; never delivered")
    ap.add_argument("--cmdlog", type=Path, required=True)
    a = ap.parse_args()
    rt.require_editable_checkout()
    refusal = rt.port_refusal(a.port)
    if refusal:
        raise SystemExit(refusal)
    provider_version = "mock_cli 0.1.0"
    meta = rt.build_meta("mock", "mock_cli", provider_version)
    meta["captures"] = [CAPTURE]
    meta["mode"] = "mock"
    server = rt._Server("mock", a.port)
    listener = None
    try:
        server.start()
        server.cao("install", str(Path(__file__).resolve().parent / "mock-factory-agent.md"))
        work = server.root / "work" / "factory"
        work.mkdir()
        listener = rt._StreamListener(f"{server.base}/agui/v1/stream")
        rt._wait("stream opened", 20.0, lambda: len(listener.frames) >= 2, server.log)
        d = Driver(server.base, listener, server, work)
        scenario(d)
        frames = list(listener.frames)
        # The send_message frames go to the side log, never to the trace (see the docstring).
        kept, mismatch = output.split_dispatched(frames, d.message_receivers)
        if mismatch:
            print("trace refused, " + mismatch)
            return 2
        # Never write a trace with a lifecycle left open (a late or lost record).
        left = lifecycle.unclosed(frames)
        if left:
            print("trace refused, lifecycles left open: " + "; ".join(left))
            return 2
        merged = output.merge_run_records(kept, d.run_records, CAPTURE)
        if a.raw_out:
            a.raw_out.write_text("\n".join(json.dumps(r) for r in merged) + "\n")
        data = ts.normalise(meta, merged)
        cmdlog = {
            "label": "MOCK agents; real MuJoCo World; simple biped proxies",
            "final_team_status": d.outcome,
            "messages": d.messages,
            "commands": d.cmd_log,
        }
        # Refuse before writing: neither file is written unless both checks pass.
        rc = output.write_outputs(a.out, a.cmdlog, data, cmdlog, leak_check, format_findings)
        if rc:
            return rc
        print(f"wrote {a.out} ({len(data)} bytes, {len(merged)} records); outcome {d.outcome}")
        server.ok = True
        return 0
    finally:
        if listener is not None:
            listener.close()
        server.stop()


if __name__ == "__main__":
    sys.exit(main())
