"""Keep a private, bounded JSONL history of usable quota readings."""

import fcntl
import hashlib
import json
import math
import os
import secrets
import stat
import time
from collections.abc import Collection, Iterable, Iterator, Mapping
from contextlib import ExitStack, contextmanager, suppress
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Annotated, BinaryIO, NoReturn

from cao_account_quotas.readers import READERS, UNLIMITED_NOTICE, Account
from pydantic import BaseModel, BeforeValidator, ConfigDict, Field

from cli_agent_orchestrator import constants

COMMON_ACCOUNT_ENV = ("HOME", "XDG_CONFIG_HOME", "XDG_DATA_HOME", "XDG_STATE_HOME")
# Only account-selecting variables belong here; per-session vars would break sharing.
ACCOUNT_ENV_VARS: dict[str, tuple[str, ...]] = {
    "claude_code": (
        "CLAUDE_CONFIG_DIR",
        "CLAUDE_CODE_OAUTH_TOKEN",
        "CLAUDE_CODE_SIMPLE",
        "ANTHROPIC_API_KEY",
        "ANTHROPIC_AUTH_TOKEN",
        "ANTHROPIC_BASE_URL",
        "CLAUDE_CODE_USE_BEDROCK",
        "CLAUDE_CODE_USE_VERTEX",
        "CLAUDE_CODE_USE_FOUNDRY",
    ),
    "codex": (
        "CODEX_HOME",
        "OPENAI_API_KEY",
        "OPENAI_BASE_URL",
        "OPENAI_ORG_ID",
        "OPENAI_ORGANIZATION",
    ),
    "antigravity_cli": (
        "ANTIGRAVITY_APP_DATA_DIR",
        "GEMINI_API_KEY",
        "GOOGLE_API_KEY",
        "GOOGLE_GEMINI_BASE_URL",
        "GOOGLE_CLOUD_PROJECT",
        "CLOUDSDK_CONFIG",
    ),
    "copilot_cli": (
        "COPILOT_GITHUB_TOKEN",
        "GH_TOKEN",
        "GITHUB_TOKEN",
        "COPILOT_GH_HOST",
        "GH_HOST",
        "GITHUB_HOST",
        "COPILOT_OFFLINE",
        "COPILOT_PROVIDER_BASE_URL",
        "COPILOT_HOME",
    ),
}
MAX_FILE_BYTES = 1024 * 1024
KEEP_FILE_BYTES = 512 * 1024
LOCK_TIMEOUT_SECONDS = 2.0
_LOCK_RETRY_SECONDS = 0.01
_READ_CHUNK_BYTES = 8192
_HEX_CHARS = frozenset("0123456789abcdef")


def _utc(value: object) -> datetime:
    """Require an ISO timestamp with an explicit offset and convert it to UTC."""
    if not isinstance(value, str):
        raise ValueError
    stamp = datetime.fromisoformat(value)
    if stamp.tzinfo is None:
        raise ValueError
    return stamp.astimezone(timezone.utc)


Timestamp = Annotated[datetime, BeforeValidator(_utc)]


class StoredQuota(BaseModel):
    """Require all quota fields, including unknown reset times."""

    model_config = ConfigDict(extra="forbid", strict=True)
    window: str
    models: str
    percent_left: float
    resets_at: Timestamp | None


class StoredAccount(BaseModel):
    """Require a complete record without filling in live reader defaults."""

    model_config = ConfigDict(extra="forbid", strict=True)
    provider: str
    account_key: str
    read_at: Timestamp
    quotas: list[StoredQuota]
    held_resets: int | None = Field(ge=0)
    error: str | None


def history_path() -> Path:
    """Return the history file under the current CAO home."""
    return constants.CAO_HOME_DIR / "account-quotas" / "readings.jsonl"


def account_key(provider: str, env: Mapping[str, str] | None = None) -> str:
    """Return a SHA-256 digest identifying the CLI login scope for ``provider``.

    :param provider: Supported provider key.
    :param env: Environment mapping to inspect; defaults to ``os.environ``.
    :returns: 64-character lowercase hexadecimal digest.
    :raises ValueError: If ``provider`` is not in :data:`ACCOUNT_ENV_VARS`.
    """
    if provider not in ACCOUNT_ENV_VARS:
        raise ValueError("unknown provider")
    source = os.environ if env is None else env
    payload = {
        "v": 1,
        "provider": provider,
        "uid": os.geteuid(),
        "env": {
            name: source.get(name) for name in (*COMMON_ACCOUNT_ENV, *ACCOUNT_ENV_VARS[provider])
        },
    }
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _has_storable_shape(account: Account) -> bool:
    """Accept readings with quotas and explicit unlimited allowances."""
    return (account.error is None and bool(account.quotas)) or (
        account.error == UNLIMITED_NOTICE and not account.quotas and account.held_resets is None
    )


def _reject_constant(value: str) -> NoReturn:
    """Reject the non-finite literals accepted by Python's JSON decoder."""
    raise ValueError


def parse_record(line: bytes) -> tuple[str, Account]:
    """Validate a single UTF-8 history record and return its account key and reading.

    :param line: Raw JSONL record bytes.
    :returns: ``(account_key, account)`` tuple with UTC timestamps.
    :raises ValueError: If the record is invalid. Never include account data.
    """
    try:
        data = json.loads(line.decode("utf-8"), parse_constant=_reject_constant)
        stored = StoredAccount.model_validate(data)
        if stored.provider not in READERS:
            raise ValueError
        if len(stored.account_key) != 64 or not all(c in _HEX_CHARS for c in stored.account_key):
            raise ValueError
        for q in stored.quotas:
            if not all(s and s.isprintable() for s in (q.window, q.models)):
                raise ValueError
            if not math.isfinite(q.percent_left) or not 0 <= q.percent_left <= 100:
                raise ValueError
        account = Account.model_validate(stored.model_dump(exclude={"account_key"}))
        if not _has_storable_shape(account):
            raise ValueError
        return stored.account_key, account
    except (UnicodeDecodeError, ValueError, RecursionError, OverflowError):
        raise ValueError("invalid stored reading") from None


def from_json(line: bytes) -> Account:
    """Validate a single UTF-8 history record.

    :param line: Raw JSONL record bytes.
    :returns: Validated reading with UTC timestamps.
    :raises ValueError: If the record is invalid. Never include account data.
    """
    return parse_record(line)[1]


def to_json(account: Account, key: str | None = None) -> bytes:
    """Serialize ``account`` with its ``account_key`` and validate it via round-trip.

    :param account: Reading to serialize.
    :param key: Precomputed account key; computed from the environment when omitted.
    :returns: UTF-8 JSON object bytes without a trailing newline.
    :raises ValueError: If the reading cannot pass :func:`parse_record`.
    """
    resolved_key = account_key(account.provider) if key is None else key
    try:
        data = account.model_dump(mode="json") | {"account_key": resolved_key}
        raw = json.dumps(data, allow_nan=False, separators=(",", ":")).encode("utf-8")
    except (TypeError, ValueError, RecursionError, OverflowError):
        raise ValueError("invalid stored reading") from None
    parse_record(raw)
    return raw


def is_storable(account: Account) -> bool:
    """Return whether ``account`` passes full history serialization and validation."""
    try:
        to_json(account)
    except ValueError:
        return False
    return True


def _check_regular(fd: int, label: str) -> None:
    """Reject symlinks, directories, FIFOs, and other non-regular files."""
    if not stat.S_ISREG(os.fstat(fd).st_mode):
        raise OSError(f"{label} is not a regular file")


def _flock_bounded(fd: int, operation: int) -> None:
    """Acquire a file lock with ``LOCK_NB`` retries up to ``LOCK_TIMEOUT_SECONDS``."""
    deadline = time.monotonic() + LOCK_TIMEOUT_SECONDS
    while True:
        try:
            fcntl.flock(fd, operation | fcntl.LOCK_NB)
            return
        except BlockingIOError:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise
            time.sleep(min(_LOCK_RETRY_SECONDS, remaining))


@contextmanager
def _locked(target: Path, *, write: bool) -> Iterator[tuple[BinaryIO, int]]:
    """Lock the sidecar lock file and open ``target`` inside a pinned directory."""
    if write:
        target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    lock_name = f"{target.name}.lock"
    with ExitStack() as stack:
        # Pin the directory so a symlink cannot redirect chmod, lock open, or replace.
        parent = os.open(target.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        stack.callback(os.close, parent)
        if write:
            os.chmod(parent, 0o700)
        lock_fd: int | None = None
        if write:
            lock_fd = os.open(
                lock_name,
                os.O_RDWR | os.O_CREAT | os.O_NONBLOCK | os.O_NOFOLLOW,
                0o600,
                dir_fd=parent,
            )
            stack.callback(os.close, lock_fd)
            _check_regular(lock_fd, "history lock path")
            os.fchmod(lock_fd, 0o600)
            _flock_bounded(lock_fd, fcntl.LOCK_EX)
        else:
            try:
                lock_fd = os.open(
                    lock_name, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW, 0o600, dir_fd=parent
                )
            except FileNotFoundError:
                lock_fd = None
            else:
                stack.callback(os.close, lock_fd)
                _check_regular(lock_fd, "history lock path")
                _flock_bounded(lock_fd, fcntl.LOCK_SH)
        # A FIFO must not block either reader or writer before the regular-file check.
        flags = (os.O_RDWR | os.O_CREAT if write else os.O_RDONLY) | os.O_NONBLOCK
        fd = os.open(target.name, flags | os.O_NOFOLLOW, 0o600, dir_fd=parent)
        stack.callback(os.close, fd)
        _check_regular(fd, "history path")
        if write:
            os.fchmod(fd, 0o600)
        elif lock_fd is None:
            _flock_bounded(fd, fcntl.LOCK_SH)
        with os.fdopen(fd, "r+b" if write else "rb", closefd=False) as stream:
            yield stream, parent


def _iter_lines_reverse(stream: BinaryIO, chunk_size: int = _READ_CHUNK_BYTES) -> Iterator[bytes]:
    """Yield non-empty lines from EOF backwards without splitting lines across chunks."""
    stream.seek(0, os.SEEK_END)
    pos = stream.tell()
    carry = b""
    while pos > 0:
        read_size = min(chunk_size, pos)
        pos -= read_size
        stream.seek(pos)
        parts = (stream.read(read_size) + carry).split(b"\n")
        carry = parts[0]
        for line in reversed(parts[1:]):
            if line:
                yield line
    if carry:
        yield carry


def _trim_locked(stream: BinaryIO, parent: int, target_name: str, fallback: bytes) -> None:
    """Atomically keep the newest newline-aligned tail when the history exceeds the cap."""
    size = stream.tell()
    if size <= MAX_FILE_BYTES:
        return
    offset = max(0, size - KEEP_FILE_BYTES)
    stream.seek(offset)
    if offset > 0:
        stream.readline()
    tail = stream.read()
    if not tail:
        tail = fallback
    tmp_name = f".{target_name}.{secrets.token_hex(8)}.tmp"
    tmp_fd = os.open(
        tmp_name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=parent
    )
    try:
        with os.fdopen(tmp_fd, "wb") as tmp_stream:
            tmp_stream.write(tail)
            tmp_stream.flush()
            os.fchmod(tmp_stream.fileno(), 0o600)
            os.fsync(tmp_stream.fileno())
        os.replace(tmp_name, target_name, src_dir_fd=parent, dst_dir_fd=parent)
    except BaseException:
        with suppress(OSError):
            os.unlink(tmp_name, dir_fd=parent)
        raise


def load_all(path: Path | None = None) -> tuple[Account, ...]:
    """Read valid lines in order, skipping damage without creating a missing file."""
    readings = []
    try:
        with _locked(history_path() if path is None else path, write=False) as (stream, _):
            for line in stream:
                with suppress(ValueError, RecursionError):
                    readings.append(from_json(line))
    except FileNotFoundError:
        return ()
    return tuple(readings)


def load_fresh(
    max_age: timedelta,
    now: datetime,
    path: Path | None = None,
    *,
    providers: Collection[str] | None = None,
) -> dict[str, Account]:
    """Reuse each requested provider's last valid reading for the current account key."""
    wanted = tuple(READERS if providers is None else (p for p in READERS if p in providers))
    if not wanted:
        return {}
    expected = {provider: account_key(provider) for provider in wanted}
    latest: dict[str, Account] = {}
    try:
        with _locked(history_path() if path is None else path, write=False) as (stream, _):
            for line in _iter_lines_reverse(stream):
                with suppress(ValueError, RecursionError):
                    key, account = parse_record(line)
                    if account.provider in latest:
                        continue
                    if expected.get(account.provider) == key:
                        latest[account.provider] = account
                        if len(latest) == len(expected):
                            break
    except FileNotFoundError:
        return {}
    return {p: r for p, r in latest.items() if timedelta(0) <= now - r.read_at <= max_age}


def append(accounts: Iterable[Account], path: Path | None = None) -> None:
    """Append usable readings, separating any torn line and trimming past the size cap."""
    encoded: list[bytes] = []
    for account in accounts:
        with suppress(ValueError):
            encoded.append(to_json(account))
    if not encoded:
        return
    payload = b"".join(line + b"\n" for line in encoded)
    target = history_path() if path is None else path
    with _locked(target, write=True) as (stream, parent):
        if stream.seek(0, os.SEEK_END):
            stream.seek(-1, os.SEEK_END)
            if stream.read(1) != b"\n":
                stream.write(b"\n")
        stream.write(payload)
        stream.flush()
        _trim_locked(stream, parent, target.name, payload)
