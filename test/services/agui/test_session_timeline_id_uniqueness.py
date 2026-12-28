"""Regression: fallback message ids must not collide once the cap saturates.

``_handle_message`` used to derive the fallback id for a TEXT_MESSAGE_CONTENT
frame carrying neither an event_id nor a message_id from ``len(self._entries)``.
Once the retention cap saturates, ``_enforce_cap`` evicts on every append, so the
pre-append length stays pinned at the cap and every later id-less message entry
got the same id (e.g. "msg-1000" with the default cap). ``TimelineEntry.id`` is
the per-entry key ``projection()`` exposes and the documented sort tiebreak, so a
duplicate id is a data-integrity defect for any id-keyed consumer.
"""

import pytest

from cli_agent_orchestrator.services.agui.session_timeline import (
    MultiAgentSessionTimeline,
)
from cli_agent_orchestrator.services.agui_stream import AGUI_TEXT_MESSAGE_CONTENT


def _content_frame(timestamp: str) -> dict:
    """A TEXT_MESSAGE_CONTENT frame with no event_id and no message_id."""
    return {"timestamp": timestamp}


def test_idless_messages_get_distinct_ids_once_cap_saturates():
    timeline = MultiAgentSessionTimeline(emitter=None, retention_cap=2)
    for index in range(5):
        timeline.handle_frame(AGUI_TEXT_MESSAGE_CONTENT, _content_frame(f"t{index}"), None)

    entries = timeline.entries()
    # Cap of 2: only the two newest messages survive, and they must differ in id.
    assert [entry.id for entry in entries] == ["msg-3", "msg-4"]
    assert len({entry.id for entry in entries}) == len(entries)

    # projection() exposes the same ids through the same single-key shape.
    projection = timeline.projection()
    assert list(projection) == ["entries"]
    assert [entry["id"] for entry in projection["entries"]] == ["msg-3", "msg-4"]


def test_idless_fallback_ids_never_repeat_within_a_timeline():
    timeline = MultiAgentSessionTimeline(emitter=None, retention_cap=3)
    ids = []
    for index in range(10):
        timeline.handle_frame(AGUI_TEXT_MESSAGE_CONTENT, _content_frame(f"t{index}"), None)
        ids.append(timeline.entries()[-1].id)
    assert len(set(ids)) == len(ids)


@pytest.mark.parametrize("message_id", [None, ""])
def test_falsey_message_id_uses_a_fallback(message_id):
    timeline = MultiAgentSessionTimeline(emitter=None, retention_cap=2)
    timeline.handle_frame(AGUI_TEXT_MESSAGE_CONTENT, {"message_id": message_id}, None)
    assert [entry.id for entry in timeline.entries()] == ["msg-0"]


def test_id_bearing_frames_keep_exactly_the_id_they_supplied():
    timeline = MultiAgentSessionTimeline(emitter=None, retention_cap=100)
    timeline.handle_frame(AGUI_TEXT_MESSAGE_CONTENT, {"timestamp": "t0"}, "event-1")
    timeline.handle_frame(AGUI_TEXT_MESSAGE_CONTENT, {"message_id": "m-2", "timestamp": "t1"}, None)
    timeline.handle_frame(AGUI_TEXT_MESSAGE_CONTENT, _content_frame("t2"), None)
    assert [entry.id for entry in timeline.entries()] == ["event-1", "m-2", "msg-0"]


def test_cap_still_evicts_oldest_first_and_entries_stay_sorted():
    timeline = MultiAgentSessionTimeline(emitter=None, retention_cap=2)
    for index in range(4):
        timeline.handle_frame(AGUI_TEXT_MESSAGE_CONTENT, _content_frame(f"t{index}"), None)

    entries = timeline.entries()
    # Oldest entries (t0, t1) were evicted first; survivors sort by started_at.
    assert [entry.started_at for entry in entries] == ["t2", "t3"]
    assert [(entry.started_at or "", entry.id) for entry in entries] == sorted(
        (entry.started_at or "", entry.id) for entry in entries
    )
