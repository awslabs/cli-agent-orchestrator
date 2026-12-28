"""The ``read_inbox`` tool: read your own waiting messages, and mark the ones dealt with (#1904)."""

import asyncio
import json
from unittest.mock import MagicMock

import pytest
import requests

from cli_agent_orchestrator.constants import API_BASE_URL
from cli_agent_orchestrator.mcp_server import server

OWN = "a1b2c3d4"
MESSAGES = f"{API_BASE_URL}/terminals/{OWN}/inbox/messages"
LIMIT = 20_000


def _row(message_id, text="hello", notice=False):
    return {
        "id": message_id,
        "sender_id": "c0ffee01",
        "receiver_id": OWN,
        "message": text,
        "status": "pending",
        "created_at": "2026-12-22T08:00:00+00:00",
        "is_system_notice": notice,
    }


def _http(payload, status=200):
    response = requests.Response()
    response.status_code = status
    response.json = MagicMock(return_value=payload)
    return response


def _answer(override, payload):
    """``override`` if the test set one; an error response is falsy, so compare with None."""
    if isinstance(override, Exception):
        raise override
    return _http(payload) if override is None else override


@pytest.fixture
def api(monkeypatch):
    """The CAO API: ``calls`` holds what the tool asked for, in order."""
    monkeypatch.setenv("CAO_TERMINAL_ID", OWN)
    fake = MagicMock(calls=[], rows=[], read=None, marked=None)

    def post(url, json=None, **_kwargs):
        fake.calls.append(("POST", url, json))
        return _answer(fake.marked, {"marked": json["ids"], "working": True})

    def get(url, params=None, **_kwargs):
        fake.calls.append(("GET", url, params))
        return _answer(fake.read, fake.rows)

    monkeypatch.setattr(requests, "post", post)
    monkeypatch.setattr(requests, "get", get)
    return fake


def _read(**kwargs):
    """Call the tool as FastMCP does, with every parameter filled in."""
    return asyncio.run(server.read_inbox(**{"mark_read": None, "after_id": 0, **kwargs}))


def _page(after_id):
    return ("GET", MESSAGES, {"status": "pending", "limit": 100, "after_id": after_id})


def test_reading_marks_nothing(api):
    api.rows = [_row(4), _row(6, "went idle", notice=True)]

    result = _read()

    assert api.calls == [_page(0)]
    keys = ("id", "sender_id", "created_at", "is_system_notice", "message")
    assert result == {
        "success": True,
        "messages": [{key: row[key] for key in keys} for row in api.rows],
        "more": False,
    }


def test_the_cursor_is_passed_on(api):
    _read(after_id=6)
    assert api.calls == [_page(6)]


def test_an_empty_list_marks_nothing(api):
    assert "marked" not in _read(mark_read=[])
    assert api.calls == [_page(0)]


def test_marks_first_then_reads_on_its_own_terminal(api):
    api.rows = [_row(9)]

    result = _read(mark_read=[4, 6])

    assert api.calls == [("POST", f"{MESSAGES}/read", {"ids": [4, 6]}), _page(0)]
    assert (result["marked"], result["working"]) == ([4, 6], True)
    assert [m["id"] for m in result["messages"]] == [9]


def test_a_reader_that_is_not_working_is_told(api):
    api.marked = _http({"marked": [], "working": False})
    result = _read(mark_read=[4])
    assert (result["success"], result["marked"], result["working"]) == (True, [], False)


@pytest.mark.parametrize(
    "failure, reason",
    [
        (requests.ConnectionError("no server"), "no server"),
        (_http({"detail": "bad ids"}, status=422), "bad ids"),
    ],
    ids=["no-connection", "http-error"],
)
def test_a_failed_mark_reads_nothing(api, failure, reason):
    api.marked = failure

    result = _read(mark_read=[4])

    assert result["success"] is False and reason in result["error"]
    assert "messages" not in result
    assert [method for method, _, _ in api.calls] == ["POST"]


@pytest.mark.parametrize(
    "failure, reason",
    [
        (requests.ConnectionError("no server"), "no server"),
        (_http({"detail": "broken"}, status=500), "broken"),
    ],
    ids=["no-connection", "http-error"],
)
def test_a_failed_read_still_reports_what_was_marked(api, failure, reason):
    api.read = failure

    result = _read(mark_read=[4])

    assert result["success"] is False and reason in result["error"]
    assert (result["marked"], result["working"]) == ([4], True)


def test_without_an_own_terminal_nothing_is_called(api, monkeypatch):
    monkeypatch.delenv("CAO_TERMINAL_ID")
    result = _read(mark_read=[4])
    assert result["success"] is False
    assert api.calls == []


def test_more_than_100_ids_says_what_to_do_and_marks_nothing(api):
    result = _read(mark_read=list(range(1, 128)))

    assert result["success"] is False
    assert "127 ids" in result["error"] and "at most 100" in result["error"]
    assert "Nothing was marked" in result["error"] and "several calls" in result["error"]
    assert api.calls == []


def test_100_ids_are_marked(api):
    assert len(_read(mark_read=list(range(1, 101)))["marked"]) == 100


WITH_AND_WITHOUT_MARKS = pytest.mark.parametrize(
    "arguments", [{}, {"mark_read": list(range(1000, 1100))}], ids=["read", "mark-and-read"]
)


class TestPageSize:
    """The limit counts the JSON text that the client gets, not only the messages' own text."""

    def _sent(self, **arguments):
        """Run the tool through FastMCP: the parsed result, and the length of its text."""

        async def run():
            tool = await server.mcp.get_tool("read_inbox")
            return await tool.run(arguments)

        (content,) = asyncio.run(run()).content
        return json.loads(content.text), len(content.text)

    def _ids(self, result):
        return [m["id"] for m in result["messages"]], result["more"]

    def _fill(self, api, over, **arguments):
        """Two messages whose page is ``over`` characters longer than the limit."""
        api.rows = [_row(1, ""), _row(2, "y")]
        _, empty = self._sent(**arguments)
        api.rows[0]["message"] = "x" * (LIMIT - empty + over)

    @WITH_AND_WITHOUT_MARKS
    def test_exactly_at_the_limit_is_one_page(self, api, arguments):
        self._fill(api, 0, **arguments)
        result, length = self._sent(**arguments)
        assert (self._ids(result), length) == (([1, 2], False), LIMIT)

    @WITH_AND_WITHOUT_MARKS
    def test_one_character_over_stops_before_that_message(self, api, arguments):
        self._fill(api, 1, **arguments)
        api.rows.append(_row(3, ""))
        assert self._ids(self._sent(**arguments)[0]) == ([1], True)

    def test_escaped_text_counts_as_it_is_sent(self, api):
        api.rows = [_row(n, '\n"\\\u00e9\u6f22' * 400) for n in range(1, 21)]
        result, length = self._sent()
        assert LIMIT - 4_000 < length <= LIMIT
        assert result["more"] is True

    def test_an_oversized_first_message_comes_whole(self, api):
        api.rows = [_row(1, "x" * (LIMIT + 1)), _row(2, "y")]
        result = _read()
        assert self._ids(result) == ([1], True)
        assert len(result["messages"][0]["message"]) == LIMIT + 1

    @pytest.mark.parametrize("count, more", [(99, False), (100, True)])
    def test_a_full_page_says_more(self, api, count, more):
        api.rows = [_row(n) for n in range(1, count + 1)]
        ids, said = self._ids(_read())
        assert (len(ids), said) == (count, more)
