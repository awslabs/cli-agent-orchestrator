"""What the robotics recorder writes, and what it refuses to write. Standard library only.

Kept apart from ``record_robotics_trace.py`` (which imports mujoco) so the example's test can
import and run it:

* ``command_log_findings``: the rule every string in the side log must pass.
* ``split_dispatched``: takes the supervisor's ``send_message`` frames out of the stream. A
  ``send_message`` reaches the ambient stream as ``CUSTOM cao.message_dispatched``, which the
  CAO Dojo leak rule refuses (L9: only ``cao.generative_ui`` may be a CUSTOM frame), so the
  recorder keeps those calls in the side log instead and the trace never holds one.
* ``merge_run_records``: puts the run-plane records among the stream frames in the order the
  trace is written, so a test can run it on synthetic frames.
* ``rejected_command`` and ``unfinished_teams``: the two refusals that stop a re-record whose
  factory order did not finish (a rejected command, or a team not done after the floor loop).
* ``write_outputs``: runs the leak rule over the trace and the side-log rule over the log, and
  writes the two files only when both pass. A refusal writes neither file.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Sequence, Tuple

# Every string in the side log must be plain words, numbers and simple punctuation (refuses a
# path, an e-mail address, a URL), must hold no dotted name such as ``build-box-3.internal``
# or ``my-laptop.local`` (refuses a host name with a domain), no run of 8+ hex digits (refuses
# a long id), no dotted-quad IPv4 address, no AWS access-key id (``AKIA``/``ASIA`` plus 16
# characters) and no ``Bearer <token>``. A single-label host name such as ``buildhost`` reads
# like a word and is NOT refused, nor is an opaque token with no such prefix. The test applies
# its own copy of this rule to the committed file (test_robotics_replay_trace.py).
_LOG_VALUE = re.compile(r"^[A-Za-z0-9 _.,;()-]*$")
_DOTTED = re.compile(r"[A-Za-z0-9-]+\.[A-Za-z][A-Za-z0-9-]*")
_HEX8 = re.compile(r"(?<![0-9A-Fa-f])[0-9A-Fa-f]{8,}(?![0-9A-Fa-f])")
_IPV4 = re.compile(r"(?<![0-9.])(?:[0-9]{1,3}\.){3}[0-9]{1,3}(?![0-9.])")
_AWS_KEY_ID = re.compile(r"(?<![A-Za-z0-9])(?:AKIA|ASIA)[A-Z0-9]{16}(?![A-Za-z0-9])")
_BEARER = re.compile(r"(?i)\bbearer\s+\S{8,}")
_LOG_DENY = (_DOTTED, _HEX8, _IPV4, _AWS_KEY_ID, _BEARER)

DISPATCHED = "cao.message_dispatched"


def command_log_findings(log: Any) -> List[str]:
    """JSON paths of side-log strings that could carry a path, e-mail, dotted host, id,
    IPv4 address, AWS access-key id or bearer token."""
    out: List[str] = []

    def walk(value: Any, path: str) -> None:
        if isinstance(value, dict):
            for k, v in value.items():
                walk(v, f"{path}.{k}")
        elif isinstance(value, list):
            for i, v in enumerate(value):
                walk(v, f"{path}[{i}]")
        elif isinstance(value, str) and (
            not _LOG_VALUE.match(value) or any(p.search(value) for p in _LOG_DENY)
        ):
            out.append(path)

    walk(log, "$")
    return out


def rejected_command(actor: str, operation: str, result: Mapping[str, Any]) -> str:
    """A refusal message when the factory rejected a command, else ``""``. A rejected command
    leaves its team where it was, so the run would end short of the order it was meant to show."""
    if result.get("status") == "rejected":
        return f"the factory rejected {actor} {operation}: {result.get('reason')}"
    return ""


def unfinished_teams(statuses: Mapping[str, str], teams: Sequence[str]) -> List[str]:
    """``team=status`` for every team in ``teams`` that is not ``done`` (a team missing from
    ``statuses`` counts as ``missing``, so an empty observation cannot pass). The recorder
    refuses to write a trace unless this is empty after the floor loop."""
    return [f"{t}={statuses.get(t, 'missing')}" for t in teams if statuses.get(t) != "done"]


def merge_run_records(
    kept: Sequence[Tuple[int, Dict[str, Any]]],
    runs: Sequence[Mapping[str, Any]],
    capture: str,
) -> List[Dict[str, Any]]:
    """The records in trace order. ``kept`` is ``split_dispatched``'s ``(stream index, frame)``
    list; each run is ``{"_at": n, "rec": record}``, where ``n`` is the number of stream frames
    that existed when the run-plane call was made, so the run goes BEFORE the stream frame with
    index ``n`` (a run at the same index as a stream frame precedes it) and a run whose ``_at``
    is past the last kept frame goes at the end. Runs keep their order among equal ``_at``."""
    ordered = sorted(runs, key=lambda r: r["_at"])
    merged: List[Dict[str, Any]] = []
    ri = 0
    for i, f in kept:
        while ri < len(ordered) and ordered[ri]["_at"] <= i:
            merged.append(ordered[ri]["rec"])
            ri += 1
        merged.append({"capture": capture, "plane": "stream", "dir": "out", "frame": f})
    merged += [r["rec"] for r in ordered[ri:]]
    return merged


def is_dispatched(frame: Dict[str, Any]) -> bool:
    return frame.get("type") == "CUSTOM" and frame.get("name") == DISPATCHED


def split_dispatched(
    frames: Sequence[Dict[str, Any]], receivers: Sequence[str]
) -> Tuple[List[Tuple[int, Dict[str, Any]]], str]:
    """``(kept, error)``: the frames to record, each with its stream index, minus every
    ``cao.message_dispatched`` frame. ``receivers`` are the terminal ids the recorder sent a
    ``send_message`` to, in order, one per side-log message. ``error`` is non-empty, and the
    trace must not be written, unless the removed frames are exactly those messages: the same
    number, to the same receivers, in the same order. Every other frame is kept as it is."""
    kept = [(i, f) for i, f in enumerate(frames) if not is_dispatched(f)]
    got = [(f.get("value") or {}).get("receiver") for f in frames if is_dispatched(f)]
    if got != list(receivers):
        return kept, (
            f"{len(got)} {DISPATCHED} frames on the stream do not match the "
            f"{len(receivers)} send_message calls in the side log"
        )
    return kept, ""


def write_outputs(
    trace_path: Path,
    log_path: Path,
    data: bytes,
    log: Dict[str, Any],
    leak_check: Callable[[bytes], list],
    format_findings: Callable[[list], str],
) -> int:
    """Write the trace and the side log, or neither. Returns 0 when both were written and 2
    when either check refused (the reason is printed); nothing is written before both pass."""
    findings = leak_check(data)
    if findings:
        print(format_findings(findings))
        return 2
    log_leaks = command_log_findings(log)
    if log_leaks:
        print("command log refused, values at: " + ", ".join(log_leaks))
        return 2
    trace_path.write_bytes(data)
    log_path.write_text(json.dumps(log, indent=1) + "\n")
    return 0
