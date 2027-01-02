"""The cao-account-quotas example plugin, called through MCP, with fake programs on the PATH."""

import asyncio
import fcntl
import json
import os
import shlex
import stat
import time
import tomllib
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from importlib.metadata import EntryPoint
from pathlib import Path
from threading import Barrier, Thread, get_ident
from unittest.mock import Mock

import pytest
from fastmcp import Client, FastMCP
from hypothesis import given
from hypothesis import strategies as st

from cli_agent_orchestrator import constants
from cli_agent_orchestrator.plugins.registry import register_mcp_server_surfaces
from cli_agent_orchestrator.services import settings_service
from cli_agent_orchestrator.utils import agent_profiles

PLUGIN = Path(__file__).parents[2] / "examples/integrations/plugins/cao-account-quotas"
PROVIDERS = {
    "claude": "claude_code",
    "codex": "codex",
    "agy": "antigravity_cli",
    "copilot": "copilot_cli",
}
LIMIT = "unknown form of the answer: ClaudeUsage.rate_limits.limits.0"
USED = "unknown form of the answer: CodexLimit.primary.usedPercent"
BUCKET = "unknown form of the answer: AntigravityUsage.command.data.groups.0.buckets.0"
SESSION = {"group": "session", "percent": 40}
WINDOW = {"usedPercent": 30, "windowDurationMins": 300, "resetsAt": 1893474000}
PREMIUM = {"id": "premium_interactions", "unlimited": False, "percentRemaining": 0}
UNKNOWN = PREMIUM | {"percentRemaining": None}
UNLIMITED = UNKNOWN | {"unlimited": True}
NOTICE = "Copilot CLI reported an unlimited premium allowance"
UNKNOWN_PERCENT = "Copilot CLI reported an unknown premium percentage"
INVALID_REPLY = "invalid response from Copilot CLI"
SNAPSHOT = {"isUnlimitedEntitlement": False, "remainingPercentage": 78.25}


@pytest.fixture
def server(monkeypatch, tmp_path):
    """An MCP server on which CAO registered the plugin from its pyproject.toml."""
    monkeypatch.setattr(constants, "CAO_HOME_DIR", tmp_path / "cao-home")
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


def monthly_snapshot(**changes):
    """Make the older Copilot response.

    :param changes: Overrides for the premium allowance.
    :returns: The monthly premium and chat snapshots.
    """
    return {"quotaSnapshots": {"premium_interactions": SNAPSHOT | changes, "chat": SNAPSHOT}}


def copilot(result, *before):
    """Simulate one framed Copilot request.

    :param result: The quota result.
    :param before: Messages to send before the reply.
    :returns: Shell steps to record the request and send the messages.
    """
    steps = [
        'printf "%s\\n" "$@" > "$0.args"',
        "IFS= read -r header && IFS= read -r end || exit 1",
        'printf "%s\\n%s\\n" "$header" "$end" >> "$0.log"',
        # Strip the header name and trailing CR. The body has no final newline.
        'size=${header#*: }; /usr/bin/head -c "${size%?}" >> "$0.log" || exit 1',
    ]
    for message in (*before, {"id": "quota", "result": result}):
        body = json.dumps({"jsonrpc": "2.0", **message}, ensure_ascii=False)
        header = f"Content-Length: {len(body.encode())}\r\n\r\n"
        steps.append(f"printf '%s' {shlex.quote(header + body)}")
    return steps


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
    program = fake(
        "claude", 'printf "%s\\n" "$@" > "$0.args"', on_stop, "/bin/sleep 60 &", *answers, "wait"
    )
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
    assert Path(f"{program}.args").read_text().splitlines() == [
        "-p",
        "--input-format",
        "stream-json",
        "--output-format",
        "stream-json",
        "--verbose",
        "--no-session-persistence",
        "--strict-mcp-config",
        "--setting-sources",
        "",
    ]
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
async def test_copilot_cli(server, fake, tmp_path, monkeypatch):
    """One default-account request keeps finite limits, even zero, alongside an uncapped one."""
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("COPILOT_HOME", str(tmp_path / "other"))
    weekly = PREMIUM | {"windowDuration": "P1W", "resetsAt": "2030-01-01T05:00:00.123Z"}
    monthly = PREMIUM | {"windowDuration": "P1M", "percentRemaining": 42.76}
    meters = [UNLIMITED, weekly, PREMIUM | {"id": "chat"}, monthly]
    notice = {"method": "notification", "params": {"text": "café"}}
    other = {"id": "other", "result": monthly_snapshot()}
    result = monthly_snapshot() | {"meters": meters}
    program = fake("copilot", *copilot(result, notice, other))
    account = (await call(server))["copilot_cli"]
    assert account["quotas"] == [
        quota("week", "premium_interactions", 0, "2030-01-01T05:00:00.123000Z"),
        quota("monthly", "premium_interactions", 42.8),
    ]
    assert (account["error"], account["held_resets"]) == (None, None)
    args = Path(f"{program}.args").read_text().splitlines()
    assert args == [
        "--headless",
        "--no-auto-update",
        "--stdio",
        "--config-dir",
        str(tmp_path / ".copilot"),
    ]
    header, body = Path(f"{program}.log").read_bytes().split(b"\r\n\r\n", 1)
    assert header == f"Content-Length: {len(body)}".encode()
    assert json.loads(body) == {
        "jsonrpc": "2.0",
        "id": "quota",
        "method": "account.getQuota",
        "params": {},
    }


@pytest.mark.asyncio
async def test_copilot_monthly_snapshot(server, fake):
    """Older CLIs can report zero, a reset and token billing in the same snapshot."""
    result = monthly_snapshot(
        remainingPercentage=0, tokenBasedBilling=True, resetDate="2030-01-01T00:00:00.000Z"
    )
    fake("copilot", *copilot(result))
    account = (await call(server))["copilot_cli"]
    assert account["quotas"] == [
        quota("monthly", "premium_interactions", 0, "2030-01-01T00:00:00Z")
    ]
    assert account["error"] is None


@pytest.mark.asyncio
async def test_copilot_optional_windows(server, fake):
    """Prefer duration, then a known display label, and never assume monthly."""
    meters = [
        PREMIUM | {"windowDuration": "P7D", "windowDisplayName": "Monthly"},
        PREMIUM | {"windowDisplayName": "Monthly"},
        PREMIUM,
    ]
    fake("copilot", *copilot({"meters": meters}))
    assert (await call(server))["copilot_cli"]["quotas"] == [
        quota("week", "premium_interactions", 0),
        quota("monthly", "premium_interactions", 0),
        quota("unknown", "premium_interactions", 0),
    ]


@given(field=st.sampled_from(["windowDisplayName", "windowDuration"]), text=st.text())
def test_copilot_unknown_window(field, text):
    """An unrecognized window never exposes account text or implies a reset."""
    with pytest.MonkeyPatch.context() as patch:
        patch.syspath_prepend(str(PLUGIN))
        from cao_account_quotas.readers import _copilot_quotas

    meter = PREMIUM | {field: "?" + text}
    (reading,) = _copilot_quotas({"meters": [meter]})
    assert reading.model_dump() == quota("unknown", "premium_interactions", 0)


@pytest.mark.parametrize(
    "meters, reason",
    [
        ([], "no premium"),
        (None, "invalid meters"),
        ([PREMIUM | {"id": "completions"}], "no premium"),
        ([PREMIUM | {"unlimited": True}], NOTICE),
        ([UNKNOWN], "unknown"),
        ([{"id": "premium_interactions", "unlimited": False}], "unknown"),
        ([PREMIUM | {"percentRemaining": False}], "percentRemaining"),
        ([PREMIUM | {"percentRemaining": 100.1}], "percentRemaining"),
        ([PREMIUM | {"percentRemaining": -0.1}], "percentRemaining"),
        ([PREMIUM | {"unlimited": "private"}], "CopilotMeter.unlimited"),
        ([{"id": "premium_interactions", "percentRemaining": None}], "CopilotMeter.unlimited"),
        ([PREMIUM | {"resetsAt": "1893474000"}], "reset"),
        ([PREMIUM | {"resetsAt": "2030-01-01T00:00:00"}], "reset"),
        ([PREMIUM | {"resetsAt": "private"}], "reset"),
    ],
)
@pytest.mark.asyncio
async def test_copilot_never_replaces_meters_with_a_snapshot(server, fake, meters, reason):
    """A legacy percentage must not hide an unavailable modern allowance."""
    fake("copilot", *copilot(monthly_snapshot() | {"meters": meters}))
    account = (await call(server))["copilot_cli"]
    assert account["quotas"] == []
    assert reason in account["error"]
    assert "private" not in str(account)


@pytest.mark.parametrize(
    "header",
    [
        "Content-Length: 900",
        "Content-Length: -1",
        "Content-Length: {size}\r\nContent-Length: {size}",
        "Other: {size}",
    ],
)
@pytest.mark.asyncio
async def test_copilot_bad_frame(server, fake, header):
    """Reject truncated or ambiguous frames even if their contents look valid."""
    body = json.dumps({"jsonrpc": "2.0", "id": "quota", "result": monthly_snapshot()})
    response = header.format(size=len(body)) + "\r\n\r\n" + body
    fake("copilot", f"printf '%s' {shlex.quote(response)}", "exit")
    account = (await call(server))["copilot_cli"]
    assert (account["quotas"], account["error"]) == ([], INVALID_REPLY)


@pytest.mark.asyncio
async def test_copilot_frame_limit(server, fake, monkeypatch):
    """Reject an oversized frame before waiting for its body."""
    monkeypatch.setattr("cao_account_quotas.readers.TIMEOUT", 1)
    fake("copilot", "printf 'Content-Length: 4194305\\r\\n\\r\\n'")
    assert (await call(server))["copilot_cli"]["error"] == INVALID_REPLY


@pytest.mark.asyncio
async def test_broken_account_does_not_stop_the_others(server, fake):
    # The programs run at the same time: each one waits until all of them have started.
    meet = ': > "$0.on"; until set -- "${0%/*}"/*.on; [ $# = 4 ]; do /bin/sleep 0.01; done'
    fake("claude", meet, "echo me")
    fake("codex", meet, *codex(rateLimits={"primary": WINDOW}))
    fake("agy", meet, *agy({"window": "5h", "remaining_fraction": 1}))
    refused = {"id": "quota", "error": {"code": -32603, "message": "private"}}
    fake("copilot", meet, *copilot(monthly_snapshot(), refused))
    accounts = await call(server)
    assert list(accounts) == ["claude_code", "codex", "antigravity_cli", "copilot_cli"]
    assert accounts["claude_code"]["error"] == "unexpected JSONDecodeError"
    assert accounts["codex"]["quotas"] == [quota("5h", "all", 70, "2030-01-01T05:00:00Z")]
    assert accounts["antigravity_cli"]["quotas"] == [quota("5h", "Group A", 100)]
    assert accounts["copilot_cli"]["quotas"] == []
    assert (
        accounts["copilot_cli"]["error"]
        == "Copilot CLI refused account.getQuota. Check your login and CLI version"
    )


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
        ("copilot", ["exit"], "the program ended without an answer"),
        ("copilot", ["printf private", "exit"], INVALID_REPLY),
        ("copilot", ["/usr/bin/head -c 4194305 /dev/zero; printf '\\r\\n\\r\\n'"], INVALID_REPLY),
        ("copilot", ["printf 'Content-Length: 1\\r\\n\\r\\n{'"], INVALID_REPLY),
        ("copilot", ["printf 'Content-Length: 8\\r\\n\\r\\n'", "exit"], INVALID_REPLY),
        ("copilot", copilot(["private"]), INVALID_REPLY),
        (
            "copilot",
            copilot({}, {"jsonrpc": "1.0", "id": "quota", "result": monthly_snapshot()}),
            INVALID_REPLY,
        ),
        (
            "copilot",
            copilot({"quotaSnapshots": {"chat": SNAPSHOT}}),
            "Copilot CLI reported no premium allowance",
        ),
        ("copilot", copilot(monthly_snapshot(isUnlimitedEntitlement=True)), NOTICE),
        ("copilot", copilot({"meters": [UNLIMITED]}), NOTICE),
        ("copilot", copilot({"meters": [PREMIUM, UNKNOWN]}), UNKNOWN_PERCENT),
        ("copilot", copilot({"meters": [UNLIMITED, UNKNOWN]}), UNKNOWN_PERCENT),
        (
            "copilot",
            copilot(monthly_snapshot(remainingPercentage="private")),
            "unknown form of the answer: CopilotSnapshot.remainingPercentage",
        ),
        (
            "copilot",
            copilot(monthly_snapshot(isUnlimitedEntitlement="private")),
            "unknown form of the answer: CopilotSnapshot.isUnlimitedEntitlement",
        ),
        (
            "copilot",
            copilot(monthly_snapshot(resetDate=123)),
            "unknown form of the answer: CopilotSnapshot.resetDate",
        ),
    ],
)
@pytest.mark.asyncio
async def test_problem(server, fake, program, steps, error):
    fake(program, *steps)
    account = (await call(server))[PROVIDERS[program]]
    # The exact text: it repeats nothing of the answer, which can hold account data.
    assert (account["quotas"], account["error"]) == ([], error)


@pytest.mark.parametrize(
    "name, steps, error",
    [
        ("claude", claude(SESSION), None),
        ("copilot", copilot(monthly_snapshot()), None),
        ("copilot", copilot({"meters": [UNLIMITED]}), NOTICE),
    ],
)
@pytest.mark.asyncio
async def test_cache_lifetime(server, fake, monkeypatch, name, steps, error, history):
    """Retry failures after one minute and share valid or unlimited readings for five."""
    from cao_account_quotas.plugin import AccountQuotasPlugin

    clock = Mock(wraps=datetime)
    clock.now.return_value = NOW
    monkeypatch.setattr("cao_account_quotas.plugin.datetime", clock)
    monkeypatch.setattr("cao_account_quotas.readers.datetime", clock)
    provider = PROVIDERS[name]
    not_installed = f"{name} is not installed, or not on the PATH of the MCP server"
    failed = (await call(server))[provider]
    assert failed["error"] == not_installed
    assert not history.history_path().exists()
    program = fake(name, 'echo start >> "$0.starts"', *steps)
    for seconds in (59, 60):
        clock.now.return_value = NOW + timedelta(seconds=seconds)
        assert (await call(server))[provider] == failed

    clock.now.return_value += timedelta(seconds=1)
    calls = await asyncio.gather(call(server), call(server))
    first = calls[0][provider]
    assert first["error"] == error
    assert calls[1][provider] == first
    assert Path(f"{program}.starts").read_text() == "start\n"
    program.unlink()
    refreshed = clock.now.return_value
    for seconds in (299, 300):
        clock.now.return_value = refreshed + timedelta(seconds=seconds)
        assert (await call(server))[provider] == first
    other = FastMCP("second")
    AccountQuotasPlugin().on_mcp_server(other)
    fake("codex", *codex(rateLimits={"primary": WINDOW}))
    shared = await call(other)
    assert shared[provider] == first
    assert shared["codex"]["quotas"]  # The first server just cached a failure.
    history.history_path().unlink()
    assert (await call(other))[provider] == first
    clock.now.return_value += timedelta(seconds=1)
    assert (await call(server))[provider]["error"] == not_installed
    assert (await call(other))[provider]["error"] == not_installed


@pytest.mark.asyncio
async def test_clock_setback(server, fake, monkeypatch):
    """A clock setback invalidates the reading in memory and on disk."""
    clock = Mock(wraps=datetime)
    clock.now.return_value = NOW
    monkeypatch.setattr("cao_account_quotas.plugin.datetime", clock)
    monkeypatch.setattr("cao_account_quotas.readers.datetime", clock)
    program = fake("codex", *codex(rateLimits={"primary": WINDOW}))
    assert (await call(server))["codex"]["quotas"]
    clock.now.return_value -= timedelta(seconds=1)
    assert (await call(server))["codex"]["quotas"]
    assert Path(f"{program}.log").read_text().count("account/rateLimits/read") == 2


@pytest.mark.asyncio
async def test_broken_history(server, profiles, fake, history, caplog):
    """Keep both tools usable and log only error types from worker threads."""
    history.history_path().mkdir(parents=True)
    program = fake("claude", *claude(SESSION))
    async with Client(server) as client:
        result = await client.call_tool(RANK, {"profiles": ["first"]})
        assert result.structured_content["result"][0]["suggested"]
    program.unlink()
    assert (await call(server))["claude_code"]["quotas"]
    logs = [r for r in caplog.records if r.name == "cao_account_quotas.plugin"]
    assert {r.getMessage() for r in logs} == {
        "quota history read failed: OSError",
        "quota history write failed: IsADirectoryError",
    }
    assert all(r.thread != get_ident() and not r.exc_info for r in logs)


@pytest.fixture(params=["claude", "copilot"])
def stubborn(server, fake, monkeypatch, request):
    """A program that never answers. It and its child ignore SIGTERM."""
    monkeypatch.setattr("cao_account_quotas.readers.STOP_TIME", 0.2)
    program = fake(request.param, "trap '' TERM", "/bin/sleep 60 &", ': > "$0.started"')
    return Path(f"{program}.started")


@pytest.mark.asyncio
async def test_time_limit(server, stubborn, monkeypatch):
    monkeypatch.setattr("cao_account_quotas.readers.TIMEOUT", 1)
    assert (await call(server))[PROVIDERS[stubborn.stem]]["error"] == "no answer in 1 seconds"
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
            stubborn.with_suffix("").unlink()
            result = await client.call_tool("get_account_quotas")
    assert f"{stubborn.stem} is not installed" in str(result.structured_content)


@pytest.mark.parametrize("cli", ["claude", "copilot"])
@pytest.mark.asyncio
async def test_program_gets_no_session_variable(server, fake, monkeypatch, cli):
    account_dirs = {"CLAUDE_CONFIG_DIR", "CODEX_HOME", "COPILOT_HOME"}
    for name in ("CAO_TERMINAL_ID", "CLAUDECODE", *account_dirs):
        monkeypatch.setenv(name, "x")
    program = fake(cli, '/usr/bin/env | /usr/bin/cut -d= -f1 > "$0.names"', "exit")
    await call(server)
    names = Path(f"{program}.names").read_text().splitlines()
    assert account_dirs <= set(names)
    assert not [name for name in names if name == "CLAUDECODE" or name.startswith("CAO_")]


NOW = datetime(2030, 1, 1, tzinfo=timezone.utc)
RANK = "rank_profiles_by_quota"
OFFSET = "2030-01-01T01:00:00+01:00"
LIMITS = [quota("5h", "all", 25, OFFSET)]
READING = dict(provider="codex", read_at=OFFSET, quotas=LIMITS, held_resets=0, error=None)


@pytest.fixture(scope="module")
def history():
    """Load the example without installing it."""
    with pytest.MonkeyPatch.context() as patch:
        patch.syspath_prepend(str(PLUGIN))
        from cao_account_quotas import history

    return history


def test_private_history(history, tmp_path, monkeypatch):
    """Resolve CAO's home at call time and protect both new and existing files."""
    monkeypatch.setattr(constants, "CAO_HOME_DIR", tmp_path / "cao-home")
    path = constants.CAO_HOME_DIR / "account-quotas" / "readings.jsonl"
    lock_path = path.with_name(f"{path.name}.lock")
    assert history.history_path() == path
    failed = history.Account(provider="codex", read_at=NOW, error="private")
    history.append([failed])
    assert history.load_all() == () and not path.parent.exists()
    valid = history.Account(**READING)
    notice = history.Account(provider="copilot_cli", read_at=NOW, error=NOTICE)
    lines = "".join(history.to_json(r).decode() + "\n" for r in (valid, notice))
    lock = Mock(wraps=fcntl.flock)
    monkeypatch.setattr(fcntl, "flock", lock)
    for count in (1, 2):
        history.append(iter([valid, failed, notice]))
        assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
        assert stat.S_IMODE(lock_path.stat().st_mode) == 0o600
        assert path.read_text() == lines * count
        assert history.load_all() == (valid, notice) * count
        path.chmod(0o644)
        lock_path.chmod(0o644)
        path.parent.chmod(0o755)
    assert [c.args[1] for c in lock.call_args_list] == [
        fcntl.LOCK_EX | fcntl.LOCK_NB,
        fcntl.LOCK_SH | fcntl.LOCK_NB,
    ] * 2


def test_history_rejects_unsafe_paths(history, tmp_path):
    """Neither reading nor appending may follow a link or accept a directory or FIFO."""
    target = tmp_path / "target"
    target.touch()
    link = tmp_path / "link"
    link.symlink_to(target)
    folder = tmp_path / "folder"
    folder.mkdir()
    fifo = tmp_path / "fifo"
    os.mkfifo(fifo)
    alias = tmp_path / "alias"
    alias.symlink_to(tmp_path, target_is_directory=True)
    for path in (link, folder, fifo, alias / "target"):
        with pytest.raises(OSError):
            history.load_all(path)
        with pytest.raises(OSError):
            history.append([history.Account(**READING)], path)
    assert not target.read_bytes()

    # The sidecar lock file must enforce the same regular-file and no-symlink checks.
    for kind in ("link", "folder", "fifo"):
        case_dir = tmp_path / f"lock-{kind}"
        case_dir.mkdir()
        data = case_dir / "readings.jsonl"
        data.touch()
        lock_file = case_dir / "readings.jsonl.lock"
        if kind == "link":
            lock_file.symlink_to(target)
        elif kind == "folder":
            lock_file.mkdir()
        else:
            os.mkfifo(lock_file)
        with pytest.raises(OSError):
            history.load_all(data)
        with pytest.raises(OSError):
            history.append([history.Account(**READING)], data)
    assert not target.read_bytes()


def test_history_freshness(history, tmp_path):
    """Check the last valid line per provider before filtering by age."""
    path = tmp_path / "readings"
    first = history.Account(**READING)
    notice = history.Account(provider="copilot_cli", read_at=NOW, error=NOTICE)
    history.append([first, notice], path)
    for seconds in (0, 299, 300, 301, -1):
        stamp = NOW - timedelta(seconds=seconds)
        last = first.model_copy(update={"read_at": stamp, "held_resets": 2})
        history.append([last], path)
        expected = {"copilot_cli": notice}
        if seconds in (0, 299, 300):
            expected["codex"] = last
        assert history.load_fresh(timedelta(minutes=5), NOW, path) == expected


def test_history_torn_tail(history, tmp_path):
    """A partial final line hides neither the previous reading nor the next append."""
    path = tmp_path / "readings"
    first = history.Account(**READING)
    history.append([first], path)
    with path.open("ab") as stream:
        stream.write(b'{"provider":')
    assert history.load_fresh(timedelta(0), NOW, path) == {"codex": first}
    last = first.model_copy(update={"held_resets": 1})
    history.append([last], path)
    assert b'{"provider":\n{' in path.read_bytes()
    assert history.load_all(path) == (first, last)


def test_history_damage(history, tmp_path):
    """Reject malformed or inconsistent records without disclosing them or losing neighbors."""
    key = history.account_key("codex")
    record = READING | {"account_key": key}
    valid = json.dumps(record).encode()

    def variants(item, **invalid):
        """Change one field at a time so no other defect can mask it."""
        yield item | {"extra": None}
        for field in item:
            yield {k: v for k, v in item.items() if k != field}
            for value in invalid[field]:
                yield item | {field: value}

    dates = [0, "2030-01-01", datetime.min.replace(tzinfo=timezone(timedelta(hours=1))).isoformat()]
    labels = ["", "\n", "\x00", "\ud800"]
    bad_keys = [123, "", "a" * 63, "a" * 65, key.upper(), "g" * 64]
    windows = variants(
        LIMITS[0], window=labels, models=labels, percent_left=[-1, 101, True, "1"], resets_at=dates
    )
    records = variants(
        record,
        provider=["private"],
        account_key=bad_keys,
        read_at=dates,
        quotas=[[], *([w] for w in windows)],
        held_resets=[True, -1, 1.0, "1"],
        error=["private", NOTICE],
    )
    bad = [b"[]", b"[" * 10000, valid.replace(b"all", b"a\xff"), b'{"held_resets":NaN,' + valid[1:]]
    bad.extend(valid.replace(b"25", n) for n in (b"NaN", b"Infinity", b"-Infinity", b"1e999"))
    bad.extend(json.dumps(r).encode() for r in records)
    bad.append(json.dumps(record | {"quotas": [], "error": NOTICE}).encode())
    bad.append(json.dumps(record | {"held_resets": None, "error": NOTICE}).encode())
    for line in bad:
        with pytest.raises(ValueError, match="^invalid stored reading$"):
            history.from_json(line)
    path = tmp_path / "readings"
    path.write_bytes(b"\n".join([valid, *bad, valid]))
    first, last = history.load_all(path)
    assert first == last == history.Account(**READING)
    assert first.read_at.tzinfo is first.quotas[0].resets_at.tzinfo is timezone.utc


def test_is_storable_matches_from_json(history, tmp_path):
    """Reject records that from_json cannot load so append never writes dead lines."""
    path = tmp_path / "readings.jsonl"
    base = history.Account(**READING)
    bad_accounts = [
        base.model_copy(update={"held_resets": -1}),
        base.model_copy(update={"provider": "unknown_provider"}),
        base.model_copy(update={"read_at": datetime(2030, 1, 1)}),
        base.model_copy(update={"quotas": [base.quotas[0].model_copy(update={"window": ""})]}),
        base.model_copy(update={"quotas": [base.quotas[0].model_copy(update={"models": "\n"})]}),
        base.model_copy(update={"quotas": [base.quotas[0].model_copy(update={"models": "\x00"})]}),
        base.model_copy(
            update={"quotas": [base.quotas[0].model_copy(update={"percent_left": float("nan")})]}
        ),
        base.model_copy(
            update={"quotas": [base.quotas[0].model_copy(update={"percent_left": float("inf")})]}
        ),
        base.model_copy(
            update={"quotas": [base.quotas[0].model_copy(update={"percent_left": 101})]}
        ),
    ]
    for bad in bad_accounts:
        assert not history.is_storable(bad)
    history.append(bad_accounts, path)
    assert not path.exists()


@pytest.mark.asyncio
async def test_account_key_isolation_and_sharing(server, fake, monkeypatch, history):
    """Isolate readings by account env vars while ignoring per-session variables."""
    from cao_account_quotas.plugin import AccountQuotasPlugin
    from cao_account_quotas.readers import READERS

    assert set(history.ACCOUNT_ENV_VARS) == set(READERS)
    secret_values = {
        "claude_code": ("CLAUDE_CONFIG_DIR", "ANTHROPIC_API_KEY"),
        "codex": ("CODEX_HOME", "OPENAI_API_KEY"),
        "antigravity_cli": ("ANTIGRAVITY_APP_DATA_DIR", "GEMINI_API_KEY"),
        "copilot_cli": ("COPILOT_GITHUB_TOKEN", "GH_HOST"),
    }
    for provider, names in secret_values.items():
        base_key = history.account_key(provider, {"HOME": "/home/a"})
        assert base_key != history.account_key(provider, {"HOME": "/home/b"})
        for name in names:
            assert base_key != history.account_key(
                provider, {"HOME": "/home/a", name: "secret-val"}
            )
        session_env = {
            "HOME": "/home/a",
            "TMUX_PANE": "%9",
            "PWD": "/other/dir",
            "ANTIGRAVITY_CONVERSATION_ID": "conv-123",
            "ANTIGRAVITY_CSRF_TOKEN": "csrf-xyz",
        }
        assert base_key == history.account_key(provider, session_env)

    monkeypatch.setenv("CLAUDE_CONFIG_DIR", "/tmp/secret-account-one")
    monkeypatch.setenv("TMUX_PANE", "%1")
    first_claude = fake("claude", *claude(SESSION | {"percent": 20}))
    assert (await call(server))["claude_code"]["quotas"][0]["percent_left"] == 80
    raw = history.history_path().read_text()
    assert "secret-account-one" not in raw

    # Different per-session variable with same login still reuses the cached reading.
    monkeypatch.setenv("TMUX_PANE", "%2")
    same_login = FastMCP("same-login")
    AccountQuotasPlugin().on_mcp_server(same_login)
    assert (await call(same_login))["claude_code"]["quotas"][0]["percent_left"] == 80
    assert Path(f"{first_claude}.log").read_text().count("skip_behaviors") == 1

    # Different login in the same CAO home must NOT reuse the other account's reading.
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", "/tmp/secret-account-two")
    second_claude = fake("claude", *claude(SESSION | {"percent": 75}))
    other_login = FastMCP("other-login")
    AccountQuotasPlugin().on_mcp_server(other_login)
    assert (await call(other_login))["claude_code"]["quotas"][0]["percent_left"] == 25
    assert Path(f"{second_claude}.log").read_text().count("skip_behaviors") == 2
    assert "secret-account-two" not in history.history_path().read_text()


@pytest.mark.asyncio
async def test_history_single_read_and_reverse_chunks(server, fake, monkeypatch, history, tmp_path):
    """Read history once per tool call and scan multi-chunk files backwards accurately."""
    spy = Mock(wraps=history.load_fresh)
    monkeypatch.setattr(history, "load_fresh", spy)
    fake("claude", *claude(SESSION))
    fake("codex", *codex(rateLimits={"primary": WINDOW}))
    fake("agy", *agy({"window": "5h", "remaining_fraction": 0.5}))
    fake("copilot", *copilot({"meters": [UNLIMITED]}))
    await call(server)
    assert spy.call_count == 1
    assert set(spy.call_args.kwargs["providers"]) == {
        "claude_code",
        "codex",
        "antigravity_cli",
        "copilot_cli",
    }

    # Verify multi-chunk reverse scan handles matching, non-matching, and torn lines.
    monkeypatch.setattr(history, "_READ_CHUNK_BYTES", 32)
    path = tmp_path / "chunked.jsonl"
    older = history.Account(**(READING | {"held_resets": 1, "read_at": NOW - timedelta(minutes=1)}))
    newer = history.Account(**(READING | {"held_resets": 5, "read_at": NOW}))
    other_env_line = history.to_json(
        newer.model_copy(update={"held_resets": 99}),
        key="0" * 64,
    )
    lines = [
        history.to_json(older),
        b'{"broken":',
        history.to_json(newer),
        other_env_line,
        b'{"partial":',
    ]
    path.write_bytes(b"\n".join(lines))
    fresh = history.load_fresh(timedelta(minutes=5), NOW, path, providers=("codex",))
    assert fresh == {"codex": newer}


def test_history_trim_and_concurrent_trim(history, tmp_path, monkeypatch):
    """Trim past MAX_FILE_BYTES on newline boundaries without losing fresh lines or mode."""
    monkeypatch.setattr(history, "MAX_FILE_BYTES", 600)
    monkeypatch.setattr(history, "KEEP_FILE_BYTES", 350)
    path = tmp_path / "readings.jsonl"
    for n in range(10):
        acc = history.Account(**(READING | {"held_resets": n}))
        history.append([acc], path)
    assert path.stat().st_size <= 600
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert not list(tmp_path.glob("*.tmp"))
    kept = history.load_all(path)
    assert kept and kept[-1].held_resets == 9
    assert history.load_fresh(timedelta(minutes=5), NOW, path)["codex"].held_resets == 9

    # A single record larger than KEEP_FILE_BYTES must remain instead of emptying the file.
    monkeypatch.setattr(history, "MAX_FILE_BYTES", 100)
    monkeypatch.setattr(history, "KEEP_FILE_BYTES", 50)
    solo = tmp_path / "solo.jsonl"
    big = history.Account(**(READING | {"held_resets": 7}))
    history.append([big], solo)
    assert history.load_all(solo) == (big,)

    # Concurrent appends triggering trims must leave valid complete lines and no temp files.
    monkeypatch.setattr(history, "MAX_FILE_BYTES", 600)
    monkeypatch.setattr(history, "KEEP_FILE_BYTES", 400)
    race = tmp_path / "race.jsonl"
    barrier = Barrier(6)

    def write(n):
        """Release writers together while trims occur."""
        account = history.Account(**(READING | {"held_resets": n}))
        barrier.wait(timeout=5)
        history.append([account], race)

    with ThreadPoolExecutor(barrier.parties) as pool:
        list(pool.map(write, range(barrier.parties)))
    assert not list(tmp_path.glob("*.tmp"))
    assert history.load_all(race)
    assert len(race.read_bytes().splitlines()) == len(history.load_all(race))


@given(value=st.one_of(st.integers(0, 100), st.floats(0, 100)))
def test_history_percentages(history, value):
    """Every valid JSON number survives a round trip with an unknown reset."""
    data = READING | {
        "account_key": history.account_key("codex"),
        "quotas": [quota("week", "all", value)],
    }
    account = history.from_json(json.dumps(data).encode())
    assert account.quotas[0].percent_left == value
    assert history.from_json(history.to_json(account)) == account


def test_concurrent_appends(history, tmp_path):
    """Each simultaneous append adds one complete line."""
    path = tmp_path / "readings"
    barrier = Barrier(8)

    def write(n):
        """Release all writers together."""
        account = history.Account(**(READING | {"held_resets": n}))
        barrier.wait(timeout=5)
        history.append([account], path)

    with ThreadPoolExecutor(barrier.parties) as pool:
        list(pool.map(write, range(barrier.parties)))
    lines = path.read_bytes().splitlines()
    assert sorted(history.from_json(s).held_resets for s in lines) == list(range(barrier.parties))


def test_history_lock_timeout_and_retry(history, tmp_path, monkeypatch):
    """Bound stalled sidecar lock waits and succeed when the lock frees in time."""
    monkeypatch.setattr(history, "LOCK_TIMEOUT_SECONDS", 0.05)
    path = tmp_path / "readings.jsonl"
    acc = history.Account(**READING)
    history.append([acc], path)
    holder: int | None = os.open(path.with_name("readings.jsonl.lock"), os.O_RDWR)
    try:
        fcntl.flock(holder, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with pytest.raises(BlockingIOError):
            history.load_fresh(timedelta(minutes=5), NOW, path)
        with pytest.raises(BlockingIOError):
            history.append([acc], path)

        monkeypatch.setattr(history, "LOCK_TIMEOUT_SECONDS", 1.0)
        fd_to_close = holder
        holder = None

        def release_later():
            """Release the exclusive lock after a short delay."""
            time.sleep(0.03)
            os.close(fd_to_close)

        releaser = Thread(target=release_later)
        releaser.start()
        try:
            assert history.load_fresh(timedelta(minutes=5), NOW, path) == {"codex": acc}
        finally:
            releaser.join(timeout=2)
    finally:
        if holder is not None:
            os.close(holder)


def test_history_fallback_lock_on_data_file(history, tmp_path, monkeypatch):
    """Bound the reader fallback lock when no sidecar lock file exists."""
    monkeypatch.setattr(history, "LOCK_TIMEOUT_SECONDS", 0.05)
    path = tmp_path / "readings.jsonl"
    acc = history.Account(**READING)
    path.write_bytes(history.to_json(acc) + b"\n")
    holder = os.open(path, os.O_RDWR)
    try:
        fcntl.flock(holder, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with pytest.raises(BlockingIOError):
            history.load_fresh(timedelta(minutes=5), NOW, path)
    finally:
        os.close(holder)


@pytest.mark.asyncio
async def test_stalled_history_lock_falls_back(server, fake, history, monkeypatch, caplog):
    """Fall back to live CLI reads when another process holds the history lock."""
    monkeypatch.setattr(history, "LOCK_TIMEOUT_SECONDS", 0.05)
    path = history.history_path()
    history.append([history.Account(**READING)], path)
    holder = os.open(path.with_name("readings.jsonl.lock"), os.O_RDWR)
    try:
        fcntl.flock(holder, fcntl.LOCK_EX | fcntl.LOCK_NB)
        fake("claude", *claude(SESSION))
        result = await call(server)
    finally:
        os.close(holder)
    assert result["claude_code"]["quotas"]
    logs = [r for r in caplog.records if r.name == "cao_account_quotas.plugin"]
    assert {r.getMessage() for r in logs} == {
        "quota history read failed: BlockingIOError",
        "quota history write failed: BlockingIOError",
    }
    assert all(not r.exc_info and str(path) not in r.getMessage() for r in logs)


def test_window_minutes(monkeypatch):
    """Compare named windows and positive durations in the same unit."""
    monkeypatch.syspath_prepend(str(PLUGIN))
    from cao_account_quotas.ranking import _window_minutes

    for minutes, labels in (
        (300, ["5h", "300 min", "5 h"]),
        (1440, ["day", "daily", "1 day"]),
        (10080, ["week", "weekly", "7 days"]),
        (43200, ["month", "monthly"]),
        (30, ["0.5 h", "30.0 min"]),
        (None, ["? min", "unknown", "0 day", "-1 min", "inf h", "2 weeks"]),
    ):
        for label in labels:
            assert _window_minutes(label) == minutes


def test_quota_ranking(monkeypatch):
    """Rank by the last reset of the best eligible group and explain every blocked group."""
    monkeypatch.syspath_prepend(str(PLUGIN))
    from cao_account_quotas.ranking import rank_profiles
    from cao_account_quotas.readers import Account

    def after(hours):
        """Return the time this many hours after the reading."""
        return NOW + timedelta(hours=hours)

    short = quota("5h", "all", 60, after(3))
    low = quota("5h", "all", 4)
    a = quota("week", "Group A", 5)
    b = quota("week", "Group B", 70, after(48))
    windows = {
        "two": [quota("week", "all", 35, after(72)), short],
        "low": [low, quota("week", "all", 80)],
        "full": [quota("week", "all", 100)],
        "both": [a, quota("week", "Group B", 0)],
        "past": [quota("week", "all", 0, after(-1 / 60))],
        "long": [quota("week", "all", 95, after(144))],
        "idle": [
            quota("5h", "all", 0, NOW),
            quota("day", "all", 100),
            quota("week", "all", 50, after(100)),
        ],
        "slow": [quota("90 days", "all", 10, after(2160))],
        "mixed": [short, quota("week", "all", 80, after(80)), quota("week", "fable", 0)],
        "groups": [a, quota("week", "Group C", 10, after(20)), b],
        "blocked": [low, b],
        "reset": [quota("week", "all", 0, NOW)],
        "general": [quota("week", "all", 10, after(30)), b],
        "equal": [quota("week", "all", 70, after(144))],
        "weekly": [short, quota("week", "all", 12)],
        "unknown": [short, quota("unknown", "all", 40)],
        "unclear": [
            quota("? min", "all", 15, after(3)),
            quota("day", "all", 50),
            quota("5h", "all", 20),
        ],
        "same": [short, quota("300 min", "all", 40)],
    }
    accounts = {
        name: Account(provider=name, quotas=qs, read_at=NOW) for name, qs in windows.items()
    }
    accounts["unlimited"] = Account(provider="unlimited", error=NOTICE, read_at=NOW)
    accounts["error"] = Account(provider="error", error="refused", read_at=NOW)
    rows = rank_profiles([(name, name) for name in accounts], accounts, 10, NOW)
    positive = ["same", "groups", "mixed", "long", "idle", "two", "equal", "general", "slow"]
    zero = ["full", "past", "reset", "weekly", "unknown", "unclear", "unlimited"]
    assert [r.profile for r in rows if r.suggested] == positive + zero
    assert [r.profile for r in rows if not r.suggested] == ["low", "both", "blocked", "error"]
    reasons = {r.profile: r.reason for r in rows}
    assert "0.486%/h" in reasons["two"] and "35%" in reasons["two"] and "72 h" in reasons["two"]
    assert "0.66%/h" in reasons["long"]
    assert "week" in reasons["idle"] and "0.5%/h" in reasons["idle"]
    assert reasons["weekly"] == "all (week) has 12% left, no known reset (0%/h)"
    assert reasons["unclear"] == "all (5h) has 20% left, no known reset (0%/h)"
    assert "0.00463%/h" in reasons["slow"]
    assert all(word in reasons["low"] for word in ("5h", "4%", "10%"))
    assert "fable" in reasons["mixed"] and "0%" in reasons["mixed"]
    assert all(word in reasons["groups"] for word in ("Group A", "5%", "Group B", "1.46%/h"))
    assert "Group A" in reasons["both"] and "Group B" in reasons["both"]
    assert "100%" in reasons["full"]
    assert all("0%/h" in reasons[name] for name in zero)
    assert NOTICE in reasons["unlimited"]
    assert "unknown" in reasons["error"] and "refused" in reasons["error"]


@given(st.lists(st.integers(0, 100)))
def test_ranking_ties(balances):
    """With no known resets, preserve caller order on each side of the threshold."""
    with pytest.MonkeyPatch.context() as patch:
        patch.syspath_prepend(str(PLUGIN))
        from cao_account_quotas.ranking import rank_profiles
        from cao_account_quotas.readers import Account

    accounts = {
        str(n): Account(provider=str(n), quotas=[quota("week", "all", n)], read_at=NOW)
        for n in set(balances)
    }
    profiles = [(str(i), str(n)) for i, n in enumerate(balances)]
    rows = rank_profiles(profiles, accounts, 10, NOW)
    assert [(int(r.profile), r.suggested) for r in rows] == [
        (i, True) for i, n in enumerate(balances) if n >= 10
    ] + [(i, False) for i, n in enumerate(balances) if n < 10]


def test_profiles_ignore_external_store(tmp_path, monkeypatch, request):
    """The profiles fixture must hide both default and configured directories."""
    (tmp_path / "outside.md").write_text("---\nprovider: codex\n---\nSynthetic worker.")
    settings = tmp_path / "external.json"
    settings.write_text(json.dumps({"agents": {"extra_dirs": [str(tmp_path)]}}))
    monkeypatch.setattr(settings_service, "SETTINGS_FILE", settings)
    monkeypatch.setattr(settings_service, "_DEFAULTS", {"codex": str(tmp_path)})
    monkeypatch.setattr(agent_profiles, "LOCAL_AGENT_STORE_DIR", tmp_path)
    assert agent_profiles.resolve_provider("outside", "") == "codex"
    request.getfixturevalue("profiles")
    assert agent_profiles.resolve_provider("outside", "") == ""


@pytest.fixture
def profiles(tmp_path, monkeypatch):
    """Install synthetic profiles in a temporary CAO store."""
    store = tmp_path / "agent-store"
    store.mkdir()
    monkeypatch.setattr(agent_profiles, "LOCAL_AGENT_STORE_DIR", store)
    monkeypatch.setattr(settings_service, "SETTINGS_FILE", tmp_path / "settings.json")
    defaults = {
        "kiro_cli": str(tmp_path / "kiro"),
        "claude_code": str(store),
        "codex": str(store),
        "cao_installed": str(tmp_path / "agent-context"),
    }
    monkeypatch.setattr(settings_service, "_DEFAULTS", defaults)
    for name, fields in {
        "first": "provider: claude_code",
        "second": "provider: codex",
        "third": "provider: copilot_cli",
        "other": "provider: kiro_cli",
        "inherit": "name: inherit",
        "broken": "provider: [private",
        "invalid": "provider: [private]",
    }.items():
        (store / f"{name}.md").write_text(f"---\n{fields}\n---\nSynthetic worker.")


@pytest.mark.asyncio
async def test_rank_profiles_by_quota(server, profiles, fake):
    """Resolve each profile independently and read only the accounts the caller needs."""
    unused = fake("agy", *agy())
    fake("claude", *claude(SESSION | {"percent": 91}))
    fake("codex", *codex(rateLimits={"primary": {"usedPercent": 90}}))
    fake("copilot", *copilot({"meters": [UNLIMITED]}))
    unresolved = ["missing-quota-test", "inherit", "../bad", "broken", "invalid"]
    names = ["first", *unresolved, "third", "other", "second", "third"]
    async with Client(server) as client:
        result = await client.call_tool(RANK, {"profiles": names})
    rows = result.structured_content["result"]
    expected = ["third", "second", "third", "first", *unresolved, "other"]
    assert [r["profile"] for r in rows] == expected
    assert [r["suggested"] for r in rows] == [True] * 3 + [False] * (len(names) - 3)
    assert rows[0]["provider"] == "copilot_cli" and NOTICE in rows[0]["reason"]
    assert rows[1]["provider"] == "codex" and "10%" in rows[1]["reason"]
    assert rows[3]["provider"] == "claude_code" and "9%" in rows[3]["reason"]
    for row in rows[4:-1]:
        assert row["provider"] is None
        assert row["reason"] == (
            "This tool could not load the profile, or the profile has no valid provider. "
            "In the second case, the worker uses the assigning terminal's provider."
        )
    assert "private" not in str(rows)
    assert rows[-1]["provider"] == "kiro_cli" and "unknown" in rows[-1]["reason"]
    assert not Path(f"{unused}.log").exists()


@pytest.mark.asyncio
async def test_provider_locks_are_independent(server, profiles, fake):
    """Rank a Codex profile while Claude is still waiting for a reply."""
    program = fake("claude", ': > "$0.started"')
    fake("codex", *codex(rateLimits={"primary": WINDOW}))
    async with Client(server) as client:
        slow = asyncio.create_task(client.call_tool(RANK, {"profiles": ["first"]}))
        try:
            async with asyncio.timeout(5):
                while not Path(f"{program}.started").exists():
                    await asyncio.sleep(0.01)
                result = await client.call_tool(RANK, {"profiles": ["second"]})
                assert result.structured_content["result"][0]["suggested"]
                assert not slow.done()
        finally:
            slow.cancel()
            with pytest.raises(asyncio.CancelledError):
                await slow


@pytest.mark.asyncio
async def test_rank_cache(server, profiles, fake):
    """Concurrent calls to both tools share one CLI start per account, even on failure."""
    first = fake("claude", *claude(SESSION))
    second = fake("codex", *codex())
    third = fake("copilot", *copilot({"meters": [UNLIMITED]}))
    async with Client(server) as client:
        rank = client.call_tool(RANK, {"profiles": ["second", "first", "first", "third"]})
        result, accounts = await asyncio.gather(rank, call(server))
    rows = result.structured_content["result"]
    assert [r["profile"] for r in rows] == ["first", "first", "third", "second"]
    assert "unknown" in rows[-1]["reason"] and accounts["codex"]["error"] in rows[-1]["reason"]
    for program, request in (
        (first, "skip_behaviors"),
        (second, "account/rateLimits/read"),
        (third, "account.getQuota"),
    ):
        assert Path(f"{program}.log").read_text().count(request) == 1


@pytest.mark.asyncio
async def test_rank_threshold(server, profiles, fake):
    """Advertise and enforce inclusive bounds while accepting fractional thresholds."""
    fake("claude", *claude(SESSION))
    fake("codex", *codex(rateLimits={"primary": {"usedPercent": 0}}))
    async with Client(server) as client:
        tool = next(t for t in await client.list_tools() if t.name == RANK)
        assert tool.annotations.read_only_hint
        limits = tool.input_schema["properties"]["min_percent_left"]
        assert limits["minimum"] == 1 and limits["maximum"] == 100
        assert "exclusiveMinimum" not in limits
        for threshold in (0, 0.9, 100.1):
            args = {"profiles": ["first"], "min_percent_left": threshold}
            assert (await client.call_tool(RANK, args, raise_on_error=False)).is_error
        for threshold, expected in ((1, True), (60, True), (60.1, False), (100, False)):
            args = {"profiles": ["first", "second"], "min_percent_left": threshold}
            rows = (await client.call_tool(RANK, args)).structured_content["result"]
            assert {r["profile"]: r["suggested"] for r in rows} == {
                "first": expected,
                "second": True,
            }
