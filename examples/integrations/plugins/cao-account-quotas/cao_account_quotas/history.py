"""Keep a private, append-only history of usable quota readings."""

import fcntl
import json
import math
import os
import stat
from collections.abc import Iterable, Iterator
from contextlib import ExitStack, contextmanager, suppress
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Annotated, BinaryIO, NoReturn

from cao_account_quotas.readers import READERS, UNLIMITED_NOTICE, Account
from pydantic import BaseModel, BeforeValidator, ConfigDict, Field

from cli_agent_orchestrator import constants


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
    read_at: Timestamp
    quotas: list[StoredQuota]
    held_resets: int | None = Field(ge=0)
    error: str | None


def history_path() -> Path:
    """Return the history file under the current CAO home."""
    return constants.CAO_HOME_DIR / "account-quotas" / "readings.jsonl"


def is_storable(account: Account) -> bool:
    """Accept readings with quotas and explicit unlimited allowances."""
    return (account.error is None and bool(account.quotas)) or (
        account.error == UNLIMITED_NOTICE and not account.quotas and account.held_resets is None
    )


def _reject_constant(value: str) -> NoReturn:
    """Reject the non-finite literals accepted by Python's JSON decoder."""
    raise ValueError


def from_json(line: bytes) -> Account:
    """Validate a single UTF-8 history record.

    :raises ValueError: If the record is invalid. Never include account data.
    """
    try:
        data = json.loads(line.decode("utf-8"), parse_constant=_reject_constant)
        stored = StoredAccount.model_validate(data)
        if stored.provider not in READERS:
            raise ValueError
        for q in stored.quotas:
            if not all(s and s.isprintable() for s in (q.window, q.models)):
                raise ValueError
            if not math.isfinite(q.percent_left) or not 0 <= q.percent_left <= 100:
                raise ValueError
        account = Account.model_validate(stored.model_dump())
        if not is_storable(account):
            raise ValueError
        return account
    except (UnicodeDecodeError, ValueError, RecursionError, OverflowError):
        raise ValueError("invalid stored reading") from None


@contextmanager
def _locked(target: Path, *, write: bool) -> Iterator[BinaryIO]:
    """Lock a regular file until its stream closes, including the final flush."""
    if write:
        target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with ExitStack() as stack:
        # Pin the directory so a symlink cannot redirect chmod or the file open.
        parent = os.open(target.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        stack.callback(os.close, parent)
        if write:
            os.chmod(parent, 0o700)
        # A FIFO must not block the reader before the regular-file check.
        flags = os.O_RDWR | os.O_CREAT if write else os.O_RDONLY | os.O_NONBLOCK
        fd = os.open(target.name, flags | os.O_NOFOLLOW, 0o600, dir_fd=parent)
        stack.callback(os.close, fd)
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise OSError("history path is not a regular file")
        if write:
            os.fchmod(fd, 0o600)
        fcntl.flock(fd, fcntl.LOCK_EX if write else fcntl.LOCK_SH)
        with os.fdopen(fd, "r+b" if write else "rb", closefd=False) as stream:
            yield stream


def load_all(path: Path | None = None) -> tuple[Account, ...]:
    """Read valid lines in order, skipping damage without creating a missing file."""
    readings = []
    try:
        with _locked(history_path() if path is None else path, write=False) as stream:
            for line in stream:
                with suppress(ValueError, RecursionError):
                    readings.append(from_json(line))
    except FileNotFoundError:
        return ()
    return tuple(readings)


def load_fresh(max_age: timedelta, now: datetime, path: Path | None = None) -> dict[str, Account]:
    """Reuse each provider's last valid reading if its age is in [0, max_age]."""
    last = {r.provider: r for r in load_all(path)}
    return {p: r for p, r in last.items() if timedelta(0) <= now - r.read_at <= max_age}


def append(accounts: Iterable[Account], path: Path | None = None) -> None:
    """Append usable readings, separating them from any interrupted final line."""
    valid = [account for account in accounts if is_storable(account)]
    if not valid:
        return
    with _locked(history_path() if path is None else path, write=True) as stream:
        if stream.seek(0, os.SEEK_END):
            stream.seek(-1, os.SEEK_END)
            if stream.read(1) != b"\n":
                stream.write(b"\n")
        for account in valid:
            stream.write((account.model_dump_json() + "\n").encode("utf-8"))
