"""The cao-account-quotas example plugin, called through MCP, with fake programs on the PATH."""

import asyncio
import json
import os
import shlex
import tomllib
from datetime import datetime, timedelta, timezone
from importlib.metadata import EntryPoint
from pathlib import Path

import pytest
from fastmcp import Client, FastMCP

from cli_agent_orchestrator.plugins.registry import register_mcp_server_surfaces

PLUGIN = Path(__file__).parents[2] / "examples/integrations/plugins/cao-account-quotas"
PROVIDERS = {"claude": "claude_code", "codex": "codex", "agy": "antigravity_cli"}
LIMIT = "unknown form of the answer: ClaudeUsage.rate_limits.limits.0"
USED = "unknown form of the answer: CodexLimit.primary.usedPercent"
BUCKET = "unknown form of the answer: AntigravityUsage.command.data.groups.0.buckets.0"
SESSION = {"group": "session", "percent": 40}
WINDOW = {"usedPercent": 30, "windowDurationMins": 300, "resetsAt": 1893474000}


@pytest.fixture
def server(monkeypatch):
    """An MCP server on which CAO registered the plugin from its pyproject.toml."""
    monkeypatch.syspath_prepend(str(PLUGIN))
    groups = tomllib.loads((PLUGIN / "pyproject.toml").read_text())["project"]["entry-points"]
    server = FastMCP("test")
    with monkeypatch.context() as patch:
        patch.setattr(
            "importlib.metadata.entry_points",
            lambda group: [EntryPoint(*point, group) for point in groups[group].items()],
        )
        register_mcp_server_surfaces(server)
    return server


@pytest.fixture
def fake(tmp_path, monkeypatch):
    """Make fake programs from lines of shell code. No other program is on the PATH.

    At the end of each test, all of them and their children must be gone.
    """
    monkeypatch.setenv("PATH", str(tmp_path))
    pipe = tmp_path / "pipe"
    os.mkfifo(pipe)
    read_end = os.open(pipe, os.O_RDONLY | os.O_NONBLOCK)

    def add(name, *steps):
        program = tmp_path / name
        lines = ["#!/bin/sh", f"exec 3> {pipe}", *steps, '/bin/cat >> "$0.log"']
        program.write_text("\n".join(lines))
        program.chmod(0o755)
        return program

    yield add
    # Each process holds the write end. This read fails as long as one of them lives.
    assert os.read(read_end, 1) == b""
    os.close(read_end)


async def call(server):
    """Call the tool and return its accounts by provider."""
    async with Client(server) as client:
        result = await client.call_tool("get_account_quotas")
    return {account["provider"]: account for account in result.structured_content["result"]}


def quota(window, models, percent_left, resets_at=None):
    """Make an expected quota."""
    return dict(window=window, models=models, percent_left=percent_left, resets_at=resets_at)


def reply(message):
    """Make a step of a fake program: log a line of input and write this answer."""
    return f'read -r line; echo "$line" >> "$0.log"; echo {shlex.quote(json.dumps(message))}'


def claude(*limits, subtype="success", **usage):
    """Make the two answers of Claude Code. The second one has the usage."""
    # The first one is longer than the line that asyncio reads by default, as in the real program.
    hello = {"subtype": "success", "response": "x" * 2**17}
    usage = {"rate_limits_available": True, "rate_limits": {"limits": limits}} | usage
    answers = hello, {"subtype": subtype, "response": usage}
    return [reply({"type": "control_response", "response": answer}) for answer in answers]


def codex(limits=None, **usage):
    """Make the answers of Codex. The second one is a notification."""
    usage = {"rateLimitsByLimitId": limits} | usage
    messages = {"id": 0, "result": {}}, {"method": "news"}, {"id": 1, "result": usage}
    return [reply(message) for message in messages]


def agy(*buckets, status="SUCCESS"):
    """Make the answer of Antigravity. Only the first group has buckets."""
    groups = [{"name": "Group A", "buckets": buckets}, {"name": "Group B"}, None]
    return [reply({"status": status, "command": {"data": {"groups": groups}}})]


@pytest.mark.asyncio
async def test_claude_code(server, fake):
    answers = claude(
        SESSION | {"resets_at": "2030-01-01T05:00:00+00:00"},
        {"group": "weekly", "percent": 104.5, "resets_at": None, "scope_key": None},
        {"group": "weekly", "percent": 25, "scope_key": "opus"},
        {"group": "monthly", "percent": 0},
        None,
    )
    # During "wait", the shell runs a trap at once. A program in the foreground would delay it.
    on_stop = "trap 'echo stopped >> \"$0.log\"; exit' TERM"
    program = fake("claude", on_stop, "/bin/sleep 60 &", *answers, "wait")
    account = (await call(server))["claude_code"]
    age = datetime.now(timezone.utc) - datetime.fromisoformat(account.pop("read_at"))
    assert timedelta(0) <= age < timedelta(minutes=1)
    assert account == {
        "provider": "claude_code",
        "quotas": [
            quota("5h", "all", 60, "2030-01-01T05:00:00Z"),
            quota("week", "all", 0),
            quota("week", "opus", 75),
            quota("monthly", "all", 100),
        ],
        "held_resets": None,
        "error": None,
    }
    log = Path(f"{program}.log").read_text()
    # Without this option, the answer takes longer with each session of the last seven days.
    assert '"skip_behaviors": true' in log
    # SIGTERM came first, so the program could end by itself.
    assert log.endswith("stopped\n")


@pytest.mark.asyncio
async def test_codex(server, fake):
    week = {"usedPercent": 101, "windowDurationMins": 10080}
    limits = {
        "codex": {"primary": WINDOW, "secondary": week},
        "model-a": {"primary": WINDOW | {"windowDurationMins": 60}, "secondary": None},
        "model-b": {"secondary": {"usedPercent": 0, "windowDurationMins": None}},
        "model-c": None,
    }
    program = fake("codex", *codex(limits, rateLimitResetCredits={"availableCount": 2}))
    account = (await call(server))["codex"]
    assert account["quotas"] == [
        quota("5h", "all", 70, "2030-01-01T05:00:00Z"),
        quota("week", "all", 0),
        quota("60 min", "model-a", 70, "2030-01-01T05:00:00Z"),
        quota("? min", "model-b", 100),
    ]
    assert (account["held_resets"], account["error"]) == (2, None)
    # One more message could redeem a held reset of the user.
    sent = [json.loads(line)["method"] for line in Path(f"{program}.log").read_text().splitlines()]
    assert sent == ["initialize", "initialized", "account/rateLimits/read"]


@pytest.mark.asyncio
async def test_antigravity_cli(server, fake):
    answer = agy(
        {"window": "5h", "remaining_fraction": 0.29, "reset_time": "2030-01-01T05:00:00Z"},
        {"window": "weekly", "remaining_fraction": 1, "reset_time": None},
        {"window": "daily", "remaining_fraction": 0},
        {"window": "monthly", "remaining_fraction": -0.01},
        {"window": "weekly", "remaining_fraction": None},
        None,
    )
    fake("agy", *answer)
    account = (await call(server))["antigravity_cli"]
    assert account["quotas"] == [
        quota("5h", "Group A", 29, "2030-01-01T05:00:00Z"),
        quota("week", "Group A", 100),
        quota("daily", "Group A", 0),
        quota("monthly", "Group A", 0),
    ]
    assert account["error"] is None


@pytest.mark.asyncio
async def test_broken_account_does_not_stop_the_others(server, fake):
    # The programs run at the same time: each one waits until all of them have started.
    meet = ': > "$0.on"; until set -- "${0%/*}"/*.on; [ $# = 3 ]; do /bin/sleep 0.01; done'
    fake("claude", meet, "echo me")
    fake("codex", meet, *codex(rateLimits={"primary": WINDOW}))
    fake("agy", meet, *agy({"window": "5h", "remaining_fraction": 1}))
    accounts = await call(server)
    assert list(accounts) == ["claude_code", "codex", "antigravity_cli"]
    assert accounts["claude_code"]["error"] == "unexpected JSONDecodeError"
    assert accounts["codex"]["quotas"] == [quota("5h", "all", 70, "2030-01-01T05:00:00Z")]
    assert accounts["antigravity_cli"]["quotas"] == [quota("5h", "Group A", 100)]


@pytest.mark.parametrize(
    "program, steps, error",
    [
        ("claude", claude(SESSION | {"percent": "40"}), f"{LIMIT}.percent"),
        ("claude", claude(SESSION | {"percent": -1}), f"{LIMIT}.percent"),
        ("claude", claude(SESSION | {"resets_at": "me"}), f"{LIMIT}.resets_at"),
        ("claude", claude(None), "the answer has no quota"),
        (
            "claude",
            claude(rate_limits_available=False, rate_limits=None),
            "Claude Code has no plan limits: it is not logged in, or it uses an API key or a cloud"
            " provider",
        ),
        ("claude", claude(subtype="error"), "Claude Code refused the request get_usage"),
        ("claude", ["echo me"], "unexpected JSONDecodeError"),
        ("claude", ["exit"], "the program ended without an answer"),
        ("codex", codex({"me": {"primary": {"usedPercent": "30"}}}), USED),
        ("codex", codex({"me": {"primary": {"usedPercent": -1}}}), USED),
        (
            "codex",
            [*codex()[:2], reply({"id": 1, "error": {"message": "me"}})],
            "Codex refused the request, for example because it has no ChatGPT login",
        ),
        ("agy", agy({"window": "me", "remaining_fraction": "1"}), f"{BUCKET}.remaining_fraction"),
        ("agy", agy({"window": "me", "remaining_fraction": 1.5}), f"{BUCKET}.remaining_fraction"),
        ("agy", ["echo me"], "unknown form of the answer: AntigravityUsage"),
        ("agy", ["exit 1"], "agy ended with an error, for example because it is not logged in"),
        ("agy", agy(status="ERROR"), "agy refused the request"),
    ],
)
@pytest.mark.asyncio
async def test_problem(server, fake, program, steps, error):
    fake(program, *steps)
    account = (await call(server))[PROVIDERS[program]]
    # The exact text: it repeats nothing of the answer, which can hold account data.
    assert (account["quotas"], account["error"]) == ([], error)


@pytest.mark.asyncio
async def test_only_a_good_reading_is_kept(server, fake, monkeypatch):
    not_installed = "claude is not installed, or not on the PATH of the MCP server"
    assert (await call(server))["claude_code"]["error"] == not_installed
    program = fake("claude", *claude(SESSION))
    # Two calls at the same time share one reading.
    calls = await asyncio.gather(call(server), call(server))
    first = calls[0]["claude_code"]
    assert first["error"] is None
    assert calls[1]["claude_code"] == first
    program.unlink()
    assert (await call(server))["claude_code"] == first
    monkeypatch.setattr("cao_account_quotas.plugin.MAX_AGE", timedelta(0))
    assert (await call(server))["claude_code"]["error"] == not_installed


@pytest.fixture
def stubborn(server, fake, monkeypatch):
    """A program that never answers. It and its child ignore SIGTERM."""
    monkeypatch.setattr("cao_account_quotas.readers.STOP_TIME", 0.2)
    program = fake("claude", "trap '' TERM", "/bin/sleep 60 &", ': > "$0.started"')
    return Path(f"{program}.started")


@pytest.mark.asyncio
async def test_time_limit(server, stubborn, monkeypatch):
    monkeypatch.setattr("cao_account_quotas.readers.TIMEOUT", 1)
    assert (await call(server))["claude_code"]["error"] == "no answer in 1 seconds"
    assert stubborn.exists()


@pytest.mark.asyncio
async def test_cancelled_call(server, stubborn):
    async with Client(server) as client:
        task = asyncio.create_task(client.call_tool("get_account_quotas"))
        # Without the cancel, this call would hold the lock for 30 seconds.
        async with asyncio.timeout(10):
            while not stubborn.exists():
                await asyncio.sleep(0.01)
            assert task.cancel()
            await asyncio.wait([task])
            # The program is gone, so the next call ends at once if the lock is free.
            stubborn.with_name("claude").unlink()
            result = await client.call_tool("get_account_quotas")
    assert "claude is not installed" in str(result.structured_content)


@pytest.mark.asyncio
async def test_program_gets_no_session_variable(server, fake, monkeypatch):
    for name in ("CAO_TERMINAL_ID", "CLAUDECODE", "CLAUDE_CONFIG_DIR", "CODEX_HOME"):
        monkeypatch.setenv(name, "x")
    program = fake("claude", '/usr/bin/env > "$0.env"', "exit")
    await call(server)
    names = [line.split("=")[0] for line in Path(f"{program}.env").read_text().splitlines()]
    assert {"CLAUDE_CONFIG_DIR", "CODEX_HOME"} <= set(names)
    assert not [name for name in names if name == "CLAUDECODE" or name.startswith("CAO_")]
