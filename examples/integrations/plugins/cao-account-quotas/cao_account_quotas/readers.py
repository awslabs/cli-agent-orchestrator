"""Ask the agent CLIs on this machine how much of their quotas is left.

The answers hold account data, so an error text has only words of this module, class names and field
names.
"""

import asyncio
import json
import os
import signal
from asyncio.subprocess import DEVNULL, PIPE, Process
from collections.abc import AsyncIterator, Iterable
from contextlib import asynccontextmanager, suppress
from datetime import datetime, timezone
from typing import Any

import anyio
from pydantic import AliasPath, AwareDatetime, BaseModel, Field, ValidationError

TIMEOUT = 30  # seconds for one program: some MCP clients give up after 60
STOP_TIME = 2  # seconds that a program has to end after SIGTERM
# What the programs call the two usual windows.
WINDOWS = {"session": "5h", "300 min": "5h", "weekly": "week", "10080 min": "week"}


class Quota(BaseModel):
    """What is left of one limit."""

    window: str
    models: str
    percent_left: float
    resets_at: AwareDatetime | None


class Account(BaseModel):
    """The quotas of one provider, or the reason why there is no reading."""

    provider: str
    read_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    quotas: list[Quota] = []
    held_resets: int | None = None
    error: str | None = None


class ReadError(Exception):
    """Why an account has no reading, in words of this module."""


@asynccontextmanager
async def _program(*command: str) -> AsyncIterator[Process]:
    """Run a program in its own process group and stop the whole group at the end."""
    # A cancel during the start would stop the program, but not its children.
    with anyio.CancelScope(shield=True):
        program = await asyncio.create_subprocess_exec(
            *command,
            stdin=PIPE,
            stdout=PIPE,
            stderr=DEVNULL,
            # A program can start the user's MCP servers. With our CAO_* variables, a cao-mcp-server
            # among them would act as this terminal. With CLAUDECODE, some versions of Claude Code
            # refuse to start. Names like CLAUDE_CONFIG_DIR must stay: they choose the account.
            env={
                name: value
                for name, value in os.environ.items()
                if name != "CLAUDECODE" and not name.startswith("CAO_")
            },
            limit=2**22,  # the default is 64 KiB for a line, and Claude Code sends long ones
            start_new_session=True,
        )
    try:
        async with asyncio.timeout(TIMEOUT):
            yield program
    finally:
        # Without the shield, a cancelled call would be cancelled again at each await below.
        # Both errors mean that the group is gone. macOS gives the second one for zombies.
        with anyio.CancelScope(shield=True), suppress(ProcessLookupError, PermissionError):
            # SIGTERM comes first, so that the program can delete its session files.
            for stop in (signal.SIGTERM, signal.SIGKILL):
                os.killpg(program.pid, stop)
                for _ in range(40):
                    await asyncio.sleep(STOP_TIME / 40)
                    os.killpg(program.pid, 0)


async def _ask(program: Process, message: dict[str, Any], key: str, value: Any) -> dict[str, Any]:
    """Send a line of JSON and return the first answer with this value. Skip notifications."""
    program.stdin.write(json.dumps(message).encode() + b"\n")
    async for line in program.stdout:
        answer = json.loads(line)
        if answer.get(key) == value:
            return answer
    raise ReadError("the program ended without an answer")


def _quota(window: str, models: str, percent_left: float, resets_at: datetime | None) -> Quota:
    """Make a quota. An unknown window keeps its name, and use above 100 % leaves 0."""
    percent_left = round(max(0, percent_left), 1)  # 100 * 0.29 is 28.999999999999996
    window = WINDOWS.get(window, window)
    return Quota(window=window, models=models, percent_left=percent_left, resets_at=resets_at)


class ClaudeLimit(BaseModel):
    """The used part of a limit in the answer of Claude Code."""

    group: str
    percent: float = Field(ge=0, strict=True)
    resets_at: AwareDatetime | None = None
    scope_key: str | None = None


class ClaudeUsage(BaseModel):
    """The used part of the answer of Claude Code."""

    rate_limits_available: bool
    limits: list[ClaudeLimit | None] | None = Field(
        None, validation_alias=AliasPath("rate_limits", "limits")
    )


async def _claude_code() -> Account:
    """Read the account of Claude Code with two control requests. Neither is a prompt."""
    command = "claude -p --input-format stream-json --output-format stream-json --verbose"
    # No session file, no MCP servers and no settings, so that no hook of the user runs.
    command += " --no-session-persistence --strict-mcp-config --setting-sources"
    # Without this option, Claude Code first reads every session file of the last seven days.
    get_usage = {"subtype": "get_usage", "skip_behaviors": True}
    async with _program(*command.split(), "") as claude:
        for request in ({"subtype": "initialize"}, get_usage):
            name = request["subtype"]
            message = {"type": "control_request", "request_id": name, "request": request}
            answer = (await _ask(claude, message, "type", "control_response"))["response"]
            if answer["subtype"] != "success":
                raise ReadError(f"Claude Code refused the request {name}")
    usage = ClaudeUsage.model_validate(answer["response"])
    if not usage.rate_limits_available:
        raise ReadError(
            "Claude Code has no plan limits: it is not logged in, or it uses an API key or a cloud"
            " provider"
        )
    quotas = [
        _quota(limit.group, limit.scope_key or "all", 100 - limit.percent, limit.resets_at)
        for limit in filter(None, usage.limits or [])
    ]
    return Account(provider="claude_code", quotas=quotas)


class CodexWindow(BaseModel):
    """The used part of a time window in the answer of Codex."""

    used_percent: float = Field(ge=0, strict=True, alias="usedPercent")
    minutes: int | None = Field(None, strict=True, alias="windowDurationMins")
    resets_at: AwareDatetime | None = Field(None, alias="resetsAt")


class CodexLimit(BaseModel):
    """The used part of a limit in the answer of Codex."""

    primary: CodexWindow | None = None
    secondary: CodexWindow | None = None


class CodexUsage(BaseModel):
    """The used part of the answer of Codex."""

    limit: Any = Field(None, alias="rateLimits")
    limits: dict[str, Any] | None = Field(None, alias="rateLimitsByLimitId")
    held_resets: int | None = Field(
        None, strict=True, validation_alias=AliasPath("rateLimitResetCredits", "availableCount")
    )


async def _codex() -> Account:
    """Read the account of Codex with three messages to its app server. None is a prompt."""
    hello = {"clientInfo": {"name": "cao-account-quotas", "title": None, "version": "0.1.0"}}
    async with _program("codex", "app-server") as codex:
        # Send nothing else here: account/rateLimitResetCredit/consume would redeem a held reset.
        await _ask(codex, {"id": 0, "method": "initialize", "params": hello}, "id", 0)
        codex.stdin.write(b'{"method": "initialized"}\n')
        answer = await _ask(codex, {"id": 1, "method": "account/rateLimits/read"}, "id", 1)
    if "error" in answer:
        raise ReadError("Codex refused the request, for example because it has no ChatGPT login")
    usage = CodexUsage.model_validate(answer["result"])
    quotas = []
    for name, part in (usage.limits or {"codex": usage.limit}).items():
        # Each limit is checked alone, because the place of an error must not show its name.
        limit = CodexLimit.model_validate(part or {})
        models = "all" if name == "codex" else name
        for window in filter(None, (limit.primary, limit.secondary)):
            length = f"{window.minutes or '?'} min"
            quotas.append(_quota(length, models, 100 - window.used_percent, window.resets_at))
    return Account(provider="codex", quotas=quotas, held_resets=usage.held_resets)


class AntigravityBucket(BaseModel):
    """The used part of a bucket in the answer of Antigravity."""

    window: str
    remaining_fraction: float | None = Field(None, le=1, strict=True)
    reset_time: AwareDatetime | None = None


class AntigravityGroup(BaseModel):
    """The used part of a model group in the answer of Antigravity."""

    name: str
    buckets: list[AntigravityBucket | None] | None = None


class AntigravityUsage(BaseModel):
    """The used part of the answer of Antigravity."""

    status: str
    groups: list[AntigravityGroup | None] | None = Field(
        None, validation_alias=AliasPath("command", "data", "groups")
    )


async def _antigravity_cli() -> Account:
    """Read the account of Antigravity with its usage command."""
    async with _program("agy", "usage", "--json") as agy:
        answer, _ = await agy.communicate(b"")  # Python 3.11 closes stdin only after an input.
    if agy.returncode != 0:
        raise ReadError("agy ended with an error, for example because it is not logged in")
    usage = AntigravityUsage.model_validate_json(answer)
    if usage.status != "SUCCESS":
        raise ReadError("agy refused the request")
    quotas = [
        _quota(bucket.window, group.name, 100 * bucket.remaining_fraction, bucket.reset_time)
        for group in filter(None, usage.groups or [])
        for bucket in filter(None, group.buckets or [])
        if bucket.remaining_fraction is not None
    ]
    return Account(provider="antigravity_cli", quotas=quotas)


READERS = {"claude_code": _claude_code, "codex": _codex, "antigravity_cli": _antigravity_cli}


async def _read(provider: str) -> Account:
    """Read one account. A problem becomes its error text, so that it never stops the others."""
    try:
        account = await READERS[provider]()
        if account.quotas:
            return account
        error = "the answer has no quota"
    except ReadError as problem:
        error = str(problem)
    except FileNotFoundError as problem:
        error = f"{problem.filename} is not installed, or not on the PATH of the MCP server"
    except TimeoutError:
        error = f"no answer in {TIMEOUT} seconds"
    except ValidationError as problem:
        # Only the place: the rest of a Pydantic error repeats the answer.
        place = ".".join(map(str, (problem.title, *problem.errors()[0]["loc"])))
        error = f"unknown form of the answer: {place}"
    except Exception as problem:
        error = f"unexpected {type(problem).__name__}"
    return Account(provider=provider, error=error)


async def read_accounts(providers: Iterable[str]) -> dict[str, Account]:
    """Read these accounts at the same time."""
    accounts = {}

    async def read(provider: str) -> None:
        accounts[provider] = await _read(provider)

    # The shields in _program do not stop the cancel that asyncio.gather sends to its tasks.
    async with anyio.create_task_group() as group:
        for provider in providers:
            group.start_soon(read, provider)
    return accounts
