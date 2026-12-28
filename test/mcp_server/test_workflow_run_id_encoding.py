"""An agent-supplied id must stay one path segment under its route prefix.

The workflow tools build ``{API_BASE_URL}/workflows/runs/{run_id}/...`` and ``load_skill``
builds ``{API_BASE_URL}/skills/{name}`` from a value the agent passes in. Left raw, ``..``
and ``?`` change which cao-server route is called.
"""

import asyncio
from unittest.mock import MagicMock, patch
from urllib.parse import urlsplit

import pytest
import requests

from cli_agent_orchestrator.mcp_server import server as mcp

PREFIX = "/workflows/runs/"

TOOLS = [
    ("post", mcp.workflow_resume),
    ("post", mcp.workflow_cancel),
    ("get", mcp.workflow_plan_approval),
    ("get", mcp.workflow_status),
    ("get", mcp.workflow_result),
    ("get", mcp.workflow_wait),
    ("get", mcp.workflow_events),
]

HOSTILE_IDS = [
    "../../terminals/abcd1234/input?message=x",
    "../../terminals/abcd1234/output",
    "run#/../../terminals/abcd1234",
    "..",
    ".",
]


def _urls_sent(method, tool, run_id):
    urls = []

    def fake(url, *args, **kwargs):
        urls.append(requests.Request(method.upper(), url).prepare().url)
        resp = MagicMock(spec=requests.Response)
        resp.status_code = 404
        resp.json.return_value = {"detail": "Not Found"}
        resp.text = "Not Found"
        return resp

    with (
        patch.dict("os.environ", {}, clear=False) as env,
        patch.object(mcp.requests, method, side_effect=fake),
    ):
        env.pop("CAO_TERMINAL_ID", None)
        asyncio.run(tool(run_id=run_id))
    return urls


@pytest.mark.parametrize("run_id", HOSTILE_IDS)
@pytest.mark.parametrize("method,tool", TOOLS, ids=[t.__name__ for _, t in TOOLS])
def test_run_id_cannot_leave_the_runs_prefix(method, tool, run_id):
    urls = _urls_sent(method, tool, run_id)

    assert urls
    for url in urls:
        parts = urlsplit(url)
        assert parts.path.startswith(PREFIX), url
        assert parts.query == "", url
        assert ".." not in parts.path.split("/"), url
        assert "." not in parts.path.split("/"), url


def test_plain_run_id_is_unchanged():
    assert mcp._path_segment("run-123_abc") == "run-123_abc"


@pytest.mark.parametrize("name", HOSTILE_IDS)
def test_load_skill_name_cannot_leave_the_skills_prefix(name):
    urls = []

    def fake(url, *args, **kwargs):
        urls.append(requests.Request("GET", url).prepare().url)
        resp = MagicMock(spec=requests.Response)
        resp.status_code = 404
        resp.raise_for_status.side_effect = requests.HTTPError("404", response=resp)
        resp.json.return_value = {"detail": "Not Found"}
        resp.text = "Not Found"
        return resp

    with patch.object(mcp.requests, "get", side_effect=fake):
        asyncio.run(mcp.load_skill(name=name))

    assert len(urls) == 1
    parts = urlsplit(urls[0])
    assert parts.path.startswith("/skills/"), urls[0]
    assert parts.query == "", urls[0]
    assert ".." not in parts.path.split("/"), urls[0]
    assert "." not in parts.path.split("/"), urls[0]
