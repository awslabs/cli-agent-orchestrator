"""Replay every recorded Kiro OSC 7501 stream and pin the status after each chunk (#1827).

``kiro_7501_replay.replay`` feeds a stream to KiroCliProvider the way the status monitor does: FIFO
reads of 256 bytes, a 32 KB rolling buffer, the buffer cleared and the provider told at each message
CAO sends. ``kiro_cli_7501_replay_statuses.json`` holds the status runs that the code returns today.
A change to status detection changes that file, so the diff shows each stretch of each stream whose
status changed. To rewrite it after an intended change:

    uv run python -m test.providers.kiro_7501_replay

The 3.14.0 streams were recorded for #1827 from kiro-cli 3.14.0, v2 and v3 engines (see each fixture's
header). The 2.x permission traces are the #1418 fixtures, replayed with no message sent.
"""

import json
from test.providers.kiro_7501_replay import (
    SNAPSHOT,
    STREAMS,
    input_points,
    load_stream,
    replay,
    report_offsets,
    runs,
)

import pytest


def _pinned() -> dict:
    return json.loads(SNAPSHOT.read_text(encoding="utf-8"))


def test_snapshot_covers_every_stream():
    """A stream added to STREAMS without a pinned result, or a stale entry, fails here."""
    assert sorted(_pinned()) == sorted(STREAMS)


@pytest.mark.parametrize("name", sorted(STREAMS))
def test_replay_matches_the_pinned_statuses(name):
    assert runs(replay(name)) == _pinned()[name]


@pytest.mark.parametrize(
    "name, reports",
    [
        (
            "3_14_0_v2_turns",
            ["working", "done", "working", "working:msg=UnVubmluZyBzaGVsbA==", "working", "done"],
        ),
        (
            "3_14_0_v3_turns",
            [
                "working",
                "done",
                "working",
                "working:msg=UnVubmluZyBQcmludCBhIG1hcmtlciBzdHJpbmc=",
                "working",
                "done",
                "working",
                "idle",
                "working",
                "done",
            ],
        ),
        ("3_14_0_v2_error", ["idle", "working", "error"]),
        (
            "3_14_0_v3_permission",
            [
                "idle",
                "working",
                "working:msg=UnVubmluZyBFY2hvIGEgdGVzdCBzdHJpbmc=",
                "blocked:kind=permission",
                "working:msg=UnVubmluZyBFY2hvIGEgdGVzdCBzdHJpbmc=",
                "working",
                "done",
                "working",
                "working:msg=UnVubmluZyBFY2hvIGEgdGVzdCBzdHJpbmc=",
                "blocked:kind=permission",
            ],
        ),
    ],
)
def test_fixture_holds_the_recorded_reports(name, reports):
    """Guard the 3.14.0 fixtures themselves: decoding works and the reports are the recorded ones."""
    payloads = [payload for _, payload in report_offsets(name)]
    assert payloads == [f"state={r}:app=kiro-cli" for r in reports]


@pytest.mark.parametrize("name", [n for n, messages in STREAMS.items() if messages])
def test_each_message_is_sent_before_its_turn_reports(name):
    """Guard the input points: each message is sent before the report that starts its turn."""
    stream = load_stream(name)
    points = input_points(stream, STREAMS[name])
    assert points == sorted(points)
    reports = report_offsets(name)
    for point, next_point in zip(points, points[1:] + [len(stream)]):
        between = [p for end, p in reports if point < end <= next_point]
        if STREAMS[name][points.index(point)] != "/quit":
            assert between and between[0].startswith("state=working"), (name, point)
