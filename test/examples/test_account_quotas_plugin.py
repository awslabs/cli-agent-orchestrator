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
from hypothesis import given
from hypothesis import strategies as st

from cli_agent_orchestrator.plugins.registry import register_mcp_server_surfaces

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
async def test_copilot_cli(server, fake):
    """One default-account request keeps finite limits, even zero, alongside an uncapped one."""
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
    assert args == ["--headless", "--no-auto-update", "--stdio"]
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
            "unknown form of the answer: CopilotMeter.percentRemaining",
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
    "name, steps", [("claude", claude(SESSION)), ("copilot", copilot(monthly_snapshot()))]
)
@pytest.mark.asyncio
async def test_only_a_good_reading_is_kept(server, fake, monkeypatch, name, steps):
    provider = PROVIDERS[name]
    not_installed = f"{name} is not installed, or not on the PATH of the MCP server"
    assert (await call(server))[provider]["error"] == not_installed
    program = fake(name, *steps)
    # Two calls at the same time share one reading.
    calls = await asyncio.gather(call(server), call(server))
    first = calls[0][provider]
    assert first["error"] is None
    assert calls[1][provider] == first
    program.unlink()
    assert (await call(server))[provider] == first
    monkeypatch.setattr("cao_account_quotas.plugin.MAX_AGE", timedelta(0))
    assert (await call(server))[provider]["error"] == not_installed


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
