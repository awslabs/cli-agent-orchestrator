"""Mutating, consent-gated setup for an experimental Remote CAO box."""

from __future__ import annotations

import base64
import hashlib
import json
import math
import os
import re
import shlex
import stat
import tempfile
import time
from pathlib import Path
from typing import Callable

from .checks import _ssh_options, check_box
from .registry import RemoteBox
from .runner import Runner, RunResult

Ask = Callable[[str], bool]
Tell = Callable[[str], None]
MARKER = "# >>> cao remote: {host} (managed by CAO; edits are replaced) >>>"
END_MARKER = "# <<< cao remote: {host} (managed by CAO; edits are replaced) <<<"
HOST_KEY_RE = re.compile(r"^ssh-ed25519 ([A-Za-z0-9+/]+={0,2})(?: [^\r\n]+)?$")
PUBLIC_KEY_RE = re.compile(r"^ssh-ed25519 ([A-Za-z0-9+/]+={0,2})(?: [^\r\n]+)?$")
SYSTEM_SSH_CONFIG = Path("/etc/ssh/ssh_config")


class ConnectError(ValueError):
    """A safe connect operation could not be completed."""


def _safe_stderr(stderr: str) -> str:
    return "".join(char if char == "\t" or " " <= char <= "~" else "?" for char in stderr.strip())[
        :300
    ]


def _atomic_write(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd, temporary = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8", errors="surrogateescape", newline="") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def _managed_blocks(box: RemoteBox, newline: str) -> str:
    host = f"cao-{box.name}"
    key = f"~/.ssh/{host}_ed25519"
    profile = shlex.quote(box.aws_profile).replace("%", "%%")
    proxy = (
        f'ProxyCommand sh -c "aws ssm start-session --profile {profile} '
        f"--region {box.region} --target %h --document-name AWS-StartSSHSession "
        "--parameters 'portNumber=%p'\""
    )
    common = [
        f"Host {host} {host}-dash",
        f"  HostName {box.instance_id}",
        f"  HostKeyAlias {host}",
        f"  User {box.user}",
        f"  IdentityFile {key}",
        "  IdentitiesOnly yes",
        "  UserKnownHostsFile ~/.ssh/cao_known_hosts",
        "  StrictHostKeyChecking yes",
        "  UpdateHostKeys no",
        f"  {proxy}",
        "  ForwardAgent no",
        "  ForwardX11 no",
        "  ServerAliveInterval 30",
        "  ServerAliveCountMax 3",
    ]
    dash = [
        f"Host {host}-dash",
        "  GatewayPorts no",
        "  LocalForward 127.0.0.1:19889 127.0.0.1:9889",
        "  ExitOnForwardFailure yes",
    ]
    chunks = [
        MARKER.format(host=f"{host}-dash"),
        *dash,
        END_MARKER.format(host=f"{host}-dash"),
        MARKER.format(host=host),
        *common,
        # Close the managed Host stanza before any user settings appended after it.
        "Host *",
        END_MARKER.format(host=host),
        "",
    ]
    return newline.join(chunks)


def _lf_lines(content: str) -> list[str]:
    """Split on LF only, as OpenSSH does, keeping each line's LF."""
    return re.findall(r"[^\n]*\n|[^\n]+\Z", content)


def _managed_spans(content: str, hosts: tuple[str, ...]) -> list[tuple[int, int]]:
    lines = _lf_lines(content)
    starts = {MARKER.format(host=host): host for host in hosts}
    ends = {END_MARKER.format(host=host): host for host in hosts}
    spans: list[tuple[int, int]] = []
    active: tuple[str, int] | None = None
    seen: set[str] = set()
    for index, line in enumerate(lines):
        marker = line.rstrip("\r\n")
        if marker.startswith(("# >>> cao remote:", "# <<< cao remote:")):
            if marker in starts:
                host = starts[marker]
                if active or host in seen:
                    raise ConnectError("SSH config has duplicate or nested CAO markers")
                active = (host, index)
            elif marker in ends:
                host = ends[marker]
                if active is None or active[0] != host:
                    raise ConnectError("SSH config has out-of-order CAO markers")
                spans.append((active[1], index + 1))
                seen.add(host)
                active = None
            elif active:
                raise ConnectError("SSH config has nested CAO markers")
    if active:
        raise ConnectError("SSH config has an unterminated CAO marker")
    return spans


def _without_spans(content: str, spans: list[tuple[int, int]]) -> str:
    lines = _lf_lines(content)
    for start, end in sorted(spans, reverse=True):
        del lines[start:end]
    return "".join(lines)


def _prepend_managed_blocks(content: str, block: str) -> str:
    return block + content


def _check_ssh_config(box: RemoteBox, home: Path) -> None:
    config = home / ".ssh" / "config"
    path = config.resolve()
    if config.is_symlink() and not path.exists():
        raise ConnectError("SSH config link has no target")
    if path.exists():
        with path.open(encoding="utf-8", errors="surrogateescape", newline="") as handle:
            content = handle.read()
        host = f"cao-{box.name}"
        _managed_spans(content, (host, f"{host}-dash"))
        # Ask the kernel as the real user: a write bit for someone else does not help us.
        if not stat.S_ISREG(path.stat().st_mode) or not os.access(path, os.W_OK):
            raise ConnectError("SSH config is not writable")
    # _atomic_write creates its temporary file in this directory, so it must be enterable too.
    if path.parent.exists() and not os.access(path.parent, os.W_OK | os.X_OK):
        raise ConnectError("SSH config directory is not writable")


def _planned_ssh_config(box: RemoteBox, home: Path) -> tuple[Path, bytes | None, str, str]:
    """Return the config path, previous bytes, current text and updated text."""
    path = (home / ".ssh" / "config").resolve()
    existed = path.exists()
    if existed:
        with path.open(encoding="utf-8", errors="surrogateescape", newline="") as handle:
            original = handle.read()
    else:
        original = ""
    newline = "\r\n" if "\r\n" in original else "\n"
    host = f"cao-{box.name}"
    spans = _managed_spans(original, (host, f"{host}-dash"))
    replacement = _managed_blocks(box, newline)
    updated = _prepend_managed_blocks(_without_spans(original, spans), replacement)
    previous = original.encode("utf-8", errors="surrogateescape") if existed else None
    return path, previous, original, updated


def _ssh_config_would_change(box: RemoteBox, home: Path) -> bool:
    _, _, original, updated = _planned_ssh_config(box, home)
    return updated != original


def update_ssh_config(
    box: RemoteBox, home: Path, on_write: Callable[[bytes | None, bytes], None] | None = None
) -> bool:
    """Idempotently replace only this box's marked SSH blocks."""
    path, previous, original, updated = _planned_ssh_config(box, home)
    if updated == original:
        return False
    # Best-effort only: another writer can change config after this compare, before replace.
    if (path.read_bytes() if path.exists() else None) != previous:
        raise ConnectError("SSH config changed during update; retry without overwriting it")
    backup = path.with_name("config.cao-backup")
    if original:
        _atomic_write(backup, original)
    _atomic_write(path, updated)
    if on_write is not None:
        on_write(previous, updated.encode("utf-8", errors="surrogateescape"))
    return True


def parse_host_key(value: str) -> str:
    lines = [line.strip() for line in value.splitlines() if line.strip()]
    if len(lines) != 1:
        raise ConnectError("SSM returned an invalid ed25519 host key (expected exactly one line)")
    match = HOST_KEY_RE.fullmatch(lines[0])
    if not match:
        raise ConnectError("SSM returned an invalid ed25519 host key")
    try:
        base64.b64decode(match.group(1), validate=True)
    except ValueError as exc:
        raise ConnectError("SSM returned an invalid ed25519 host key") from exc
    return f"ssh-ed25519 {match.group(1)}"


def parse_public_key(value: str) -> str:
    """Accept exactly one syntactically valid ed25519 public-key line."""
    lines = [line.strip() for line in value.splitlines() if line.strip()]
    if len(lines) != 1:
        raise ConnectError("SSH public key must be exactly one ed25519 public-key line")
    match = PUBLIC_KEY_RE.fullmatch(lines[0])
    if not match:
        raise ConnectError("SSH public key must be an ed25519 public-key line")
    try:
        base64.b64decode(match.group(1), validate=True)
    except ValueError as exc:
        raise ConnectError("SSH public key must be an ed25519 public-key line") from exc
    return lines[0]


def _command_id(result: RunResult) -> str:
    try:
        return str(json.loads(result.stdout)["Command"]["CommandId"])
    except (KeyError, TypeError, ValueError) as exc:
        raise ConnectError("could not obtain SSM command id") from exc


def _run_command(runner: Runner, box: RemoteBox, command: str, timeout: float = 30.0) -> str:
    sent = runner.run(
        [
            "aws",
            "ssm",
            "send-command",
            "--document-name",
            "AWS-RunShellScript",
            "--timeout-seconds",
            str(max(30, math.ceil(timeout))),
            "--instance-ids",
            box.instance_id,
            "--parameters",
            json.dumps({"commands": [command]}),
            "--profile",
            box.aws_profile,
            "--region",
            box.region,
            "--output",
            "json",
        ]
    )
    if sent.returncode:
        raise ConnectError(f"SSM Run Command could not be started: {_safe_stderr(sent.stderr)}")
    command_id = _command_id(sent)
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        result = runner.run(
            [
                "aws",
                "ssm",
                "get-command-invocation",
                "--command-id",
                command_id,
                "--instance-id",
                box.instance_id,
                "--profile",
                box.aws_profile,
                "--region",
                box.region,
                "--output",
                "json",
            ]
        )
        if result.returncode:
            if not re.search(r"(?:^|\()InvocationDoesNotExist(?:\)|:)", result.stderr):
                raise ConnectError(f"SSM Run Command polling failed: {_safe_stderr(result.stderr)}")
        else:
            try:
                payload = json.loads(result.stdout)
                if payload.get("Status") == "Success":
                    return str(payload.get("StandardOutputContent", ""))
                if payload.get("Status") in {"Failed", "Cancelled", "TimedOut"}:
                    stderr = _safe_stderr(str(payload.get("StandardErrorContent") or ""))
                    raise ConnectError(
                        f"SSM Run Command {payload['Status']} (response code "
                        f"{payload.get('ResponseCode', 'unknown')}): {stderr}"
                    )
            except json.JSONDecodeError as exc:
                raise ConnectError("SSM returned invalid command output") from exc
        time.sleep(0.2)
    try:
        cancelled = runner.run(
            [
                "aws",
                "ssm",
                "cancel-command",
                "--command-id",
                command_id,
                "--profile",
                box.aws_profile,
                "--region",
                box.region,
            ],
        )
    except Exception:
        raise ConnectError("SSM Run Command timed out (cancellation failed: exception)") from None
    if cancelled.returncode:
        raise ConnectError(
            f"SSM Run Command timed out (cancellation failed: {cancelled.returncode})"
        )
    raise ConnectError("SSM Run Command timed out (cancellation requested)")


def _fingerprint(key: str) -> str:
    digest = hashlib.sha256(base64.b64decode(key.split()[-1])).digest()
    return "SHA256:" + base64.b64encode(digest).decode("ascii").rstrip("=")


def _pin_line(host: str, line: str) -> bool:
    return re.match(rf"^{re.escape(host)}[ \t]", line) is not None


def _pin_lines(content: str) -> list[str]:
    return _lf_lines(content)


def _existing_user(box: RemoteBox, runner: Runner, home: Path) -> str | None:
    config = home / ".ssh" / "config"
    if not config.exists():
        return None
    content = config.read_bytes().decode("utf-8", errors="surrogateescape")
    host = f"cao-{box.name}"
    spans = _managed_spans(content, (host, f"{host}-dash"))
    temporary = None
    try:
        command = ["ssh", "-o", "ForwardAgent=no", "-G"]
        if spans:
            fd, temporary = tempfile.mkstemp(prefix=".cao-check-", dir=config.resolve().parent)
            with os.fdopen(fd, "w", encoding="utf-8", errors="surrogateescape") as handle:
                cleaned = _without_spans(content, spans)
                handle.write(cleaned)
                if cleaned and not cleaned.endswith("\n"):
                    handle.write("\n")
                handle.write("Match all\n")
                handle.write(f"Include {SYSTEM_SSH_CONFIG}\n")
            command.extend(["-F", temporary])
        result = runner.run([*command, host])
        options = _ssh_options(result)
        if result.returncode or not options.get("hostname"):
            raise ConnectError(f"cannot resolve SSH config for {host} without CAO's managed blocks")
        if options["hostname"] != [box.instance_id]:
            return None
        return options.get("user", [None])[0]
    finally:
        if temporary is not None:
            os.unlink(temporary)


def _pin_action(box: RemoteBox, home: Path, rekey: bool) -> str | None:
    """The pin prompt, or None when ensure_host_key would run no SSM read.

    ensure_host_key reads the key through SSM only when no pin exists yet or
    --rekey is set; a valid pin without --rekey is used as it is.
    """
    path = home / ".ssh" / "cao_known_hosts"
    old = ""
    if path.exists():
        with path.open(encoding="utf-8", newline="") as handle:
            old = handle.read()
    host = f"cao-{box.name}"
    pinned = any(_pin_line(host, line) for line in _pin_lines(old))
    if pinned and not rekey:
        return None
    source = f"Read the host key of {host} as root through SSM Run Command"
    if pinned:
        return f"{source} to check its pin in ~/.ssh/cao_known_hosts"
    return f"{source} and pin it in ~/.ssh/cao_known_hosts"


def ensure_host_key(
    box: RemoteBox,
    runner: Runner,
    home: Path,
    rekey: bool = False,
    ask: Ask | None = None,
    tell: Tell | None = None,
    confirm: Ask | None = None,
) -> bool:
    """Pin one SSM-obtained key, refusing an unexpected replacement.

    Replacing an existing pin asks ``confirm`` (``ask`` when it is None), so a
    caller can keep that question even when it approves setup prompts itself.
    """
    path = home / ".ssh" / "cao_known_hosts"
    host = f"cao-{box.name}"
    replace = confirm if confirm is not None else ask
    if path.exists():
        with path.open(encoding="utf-8", newline="") as handle:
            old = handle.read()
    else:
        old = ""
    matching = [line for line in _pin_lines(old) if _pin_line(host, line)]
    duplicate = len(matching) > 1
    if duplicate and not rekey:
        raise ConnectError(
            f"multiple pinned host keys for {host} in {path}; "
            "rerun with --rekey or delete the extra lines"
        )
    pinned = None
    readable = None
    if matching and not duplicate:
        try:
            readable = parse_host_key(matching[0][len(host) + 1 :])
            if matching[0].rstrip("\r\n") == f"{host} {readable}":
                pinned = readable
        except ConnectError:
            pass
        if pinned is None and not rekey:
            raise ConnectError(
                f"invalid pinned host key in {path} for {host}; rerun with --rekey to replace it"
            )
    if pinned and not rekey:
        return False
    key = parse_host_key(_run_command(runner, box, "cat /etc/ssh/ssh_host_ed25519_key.pub"))
    desired = f"{host} {key}"
    if matching and not duplicate and matching[0].rstrip("\r\n") == desired:
        return False
    if matching and rekey:
        if tell is None or replace is None:
            raise ConnectError(f"host key replacement for {host} declined")
        if duplicate:
            for line in matching:
                try:
                    old_key = parse_host_key(line[len(host) + 1 :])
                except ConnectError:
                    continue
                tell(f"Old host key fingerprint for {host}: {_fingerprint(old_key)}")
            action = f"Replace multiple pinned host keys in {path} for {host}"
        elif pinned is None:
            if readable is None:
                tell(f"The pinned host key for {host} can't be read, so it has no old fingerprint")
            else:
                tell(f"Old host key fingerprint for {host}: {_fingerprint(readable)}")
            action = f"Replace invalid pinned host key in {path} for {host}"
        else:
            tell(f"Old host key fingerprint for {host}: {_fingerprint(matching[0])}")
            action = f"Replace changed host key for {host}"
        tell(f"New host key fingerprint for {host}: {_fingerprint(desired)}")
        if not replace(action):
            raise ConnectError(f"host key replacement for {host} declined")
    remaining = "".join(line for line in _pin_lines(old) if not _pin_line(host, line))
    newline = "\r\n" if "\r\n" in old else "\n"
    if remaining and not remaining.endswith("\n"):
        remaining += newline
    _atomic_write(path, remaining + desired + newline)
    return True


def install_public_key(box: RemoteBox, runner: Runner, home: Path) -> None:
    """Install this laptop's public key using a bounded, idempotent Run Command."""
    path = home / ".ssh" / f"cao-{box.name}_ed25519.pub"
    if not path.exists():
        raise ConnectError(f"SSH public key {path.name} is missing")
    public_key = parse_public_key(path.read_text(encoding="utf-8"))
    encoded = base64.b64encode(public_key.encode("utf-8")).decode("ascii")
    script = (
        "umask 077; mkdir -p ~/.ssh; chmod 700 ~/.ssh; "
        "touch ~/.ssh/authorized_keys; chmod 600 ~/.ssh/authorized_keys; "
        f"key=$(printf %s {encoded} | base64 -d); "
        'grep -qxF "$key" ~/.ssh/authorized_keys || { '
        "if [ -s ~/.ssh/authorized_keys ] && "
        '[ "$(tail -c 1 ~/.ssh/authorized_keys | wc -l)" -eq 0 ]; then '
        "printf '\\n' >> ~/.ssh/authorized_keys; fi; "
        "printf '%s\\n' \"$key\" >> ~/.ssh/authorized_keys; }"
    )
    command = f"runuser -u {shlex.quote(box.user)} -- sh -c {shlex.quote(script)}"
    _run_command(runner, box, command)


def remove_ssh_artifacts(box: RemoteBox, home: Path) -> bool:
    """Remove only a box's marked config blocks and pinned host-key line."""
    host = f"cao-{box.name}"
    changed = False
    config = (home / ".ssh" / "config").resolve()
    if config.exists():
        original = config.read_bytes().decode("utf-8", errors="surrogateescape")
        try:
            spans = _managed_spans(original, (host, f"{host}-dash"))
        except ConnectError as exc:
            # A hand-damaged block is never edited; say which lines to fix.
            raise ConnectError(
                f"{exc} in {home / '.ssh' / 'config'}; fix or delete the CAO marker lines "
                f"for {host}, then run remove again"
            ) from exc
        updated = _without_spans(original, spans)
        if updated != original:
            _atomic_write(config.with_name("config.cao-backup"), original)
            _atomic_write(config, updated)
            changed = True
    known_hosts = home / ".ssh" / "cao_known_hosts"
    if known_hosts.exists():
        with known_hosts.open(encoding="utf-8", newline="") as handle:
            original = handle.read()
        updated = "".join(line for line in _pin_lines(original) if not _pin_line(host, line))
        if updated != original:
            _atomic_write(known_hosts, updated)
            changed = True
    return changed


def has_ssh_artifacts(box: RemoteBox, home: Path) -> bool:
    """Return whether this box has managed local SSH artifacts to clean up."""
    host = f"cao-{box.name}"
    config = home / ".ssh" / "config"
    if config.exists():
        config_text = config.read_bytes().decode("utf-8", errors="surrogateescape")
        try:
            if _managed_spans(config_text, (host, f"{host}-dash")):
                return True
        except ConnectError:
            # Broken markers are still CAO entries; removal reports why it can't clean them.
            return True
    known_hosts = home / ".ssh" / "cao_known_hosts"
    if not known_hosts.exists():
        return False
    with known_hosts.open(encoding="utf-8", newline="") as handle:
        return any(_pin_line(host, line) for line in _pin_lines(handle.read()))


def attach_argv(box: RemoteBox) -> list[str]:
    host = f"cao-{box.name}"
    if box.mode == "herdr":
        return ["herdr", "--remote", host, "--session", f"cao-{box.instance_id}"]
    return ["ssh", "-o", "ForwardAgent=no", "-t", host, "tmux", "attach"]


def ready_lines(box: RemoteBox) -> list[str]:
    host = f"cao-{box.name}"
    lines = ["Ready:", f"OK   SSH config: {host}", f"OK   host key: {host}"]
    lines.append(f"Attach: {' '.join(attach_argv(box))}")
    if box.mode == "herdr":
        lines.append(
            f"First time: herdr machine add {host} --remote-session cao-{box.instance_id} --label {box.name}"
        )
    lines.append(f"Dashboard: ssh -N {host}-dash  # http://127.0.0.1:19889")
    return lines


def connect(
    box: RemoteBox,
    runner: Runner,
    home: Path,
    ask: Ask,
    tell: Tell,
    no_attach: bool = False,
    rekey: bool = False,
    confirm: Ask | None = None,
) -> int:
    """Run checks, perform approved setup, then attach or print instructions.

    ``confirm`` answers host-key replacements under ``--rekey``; it defaults to ``ask``.
    """
    checks = check_box(box, runner, home)
    for check in checks:
        tell(check.rendered())
    needs_login = any(check.name == "aws-login" and check.status == "FIX" for check in checks)
    setup_checks = {"aws-login", "ssh-key", "ssh-config", "ssh-connect"}
    if needs_login:
        setup_checks.update({"instance", "ssm"})
    if any(check.status == "FIX" and check.name not in setup_checks for check in checks):
        return 1
    if needs_login:
        action = f"Run aws sso login --profile {box.aws_profile}"
        tell(action)
        if not ask(action):
            return 1
        if runner.run_interactive(["aws", "sso", "login", "--profile", box.aws_profile]).returncode:
            tell("FIX  aws-login: SSO login failed")
            return 1
        checks = check_box(box, runner, home)
        for check in checks:
            tell(check.rendered())
        if any(
            check.status == "FIX" and check.name not in {"ssh-key", "ssh-config", "ssh-connect"}
            for check in checks
        ):
            return 1
    first_checks_ok = all(check.status == "OK" for check in checks)
    _check_ssh_config(box, home)
    if any(check.name == "ssh-config" and check.status == "OK" for check in checks):
        existing_user = _existing_user(box, runner, home)
        if existing_user is not None and existing_user != box.user:
            tell(
                f"FIX  ssh user: cao-{box.name} resolves to {existing_user}, but registration "
                f"uses {box.user}; pass --user when registering, fix the registration, "
                f"or fix the Host cao-{box.name} entry in ~/.ssh/config"
            )
            return 1
    key = home / ".ssh" / f"cao-{box.name}_ed25519"
    key_created = False
    if not key.exists():
        action = f"Create SSH key {key.name}"
        tell(action)
        if not ask(action):
            return 1
        key.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        if runner.run_interactive(
            ["ssh-keygen", "-t", "ed25519", "-f", str(key), "-C", f"cao-{box.name}"]
        ).returncode:
            tell("FIX  ssh key: ssh-keygen failed")
            return 1
        key_created = True
    if _ssh_config_would_change(box, home):
        action = f"Update managed SSH entries for cao-{box.name}"
        tell(action)
        if not ask(action):
            return 1
    pin_action = _pin_action(box, home, rekey)
    if pin_action is not None:
        tell(pin_action)
        if not ask(pin_action):
            return 1
    known_hosts = home / ".ssh" / "cao_known_hosts"
    previous_pin = known_hosts.read_bytes() if known_hosts.exists() else None
    config = (home / ".ssh" / "config").resolve()
    try:
        pin_changed = ensure_host_key(box, runner, home, rekey, ask, tell, confirm)
    except ConnectError as exc:
        if "declined" in str(exc):
            tell(f"FIX  host key: {exc}")
            return 1
        raise
    written_config: tuple[bytes | None, bytes] | None = None
    written_pin = known_hosts.read_bytes() if pin_changed else None

    def record_config_write(previous: bytes | None, written: bytes) -> None:
        nonlocal written_config
        written_config = (previous, written)

    def restore_files() -> None:
        if written_config is not None:
            previous_config, written = written_config
            if config.exists() and config.read_bytes() == written:
                if previous_config is None:
                    config.unlink()
                else:
                    _atomic_write(config, previous_config.decode("utf-8", errors="surrogateescape"))
            else:
                tell("Warning: SSH config changed after CAO wrote it; leaving it untouched")
        if pin_changed:
            if known_hosts.exists() and known_hosts.read_bytes() == written_pin:
                if previous_pin is None:
                    known_hosts.unlink()
                else:
                    _atomic_write(known_hosts, previous_pin.decode("utf-8"))
            else:
                tell("Warning: host key pin changed after CAO wrote it; leaving it untouched")

    try:
        config_changed = update_ssh_config(box, home, on_write=record_config_write)
    except Exception:
        restore_files()
        raise
    if first_checks_ok and not key_created and not pin_changed and not config_changed:
        return _finish_connect(box, runner, tell, no_attach)
    return _probe_and_attach(box, runner, home, ask, tell, no_attach, key, restore_files)


def _finish_connect(box: RemoteBox, runner: Runner, tell: Tell, no_attach: bool) -> int:
    if no_attach:
        for line in ready_lines(box):
            tell(line)
        return 0
    return runner.run_interactive(attach_argv(box)).returncode


def _probe_and_attach(
    box: RemoteBox,
    runner: Runner,
    home: Path,
    ask: Ask,
    tell: Tell,
    no_attach: bool,
    key: Path,
    restore_files: Callable[[], None],
) -> int:
    successful = False

    def mark_ready() -> None:
        nonlocal successful
        successful = True

    try:
        return _probe(box, runner, home, ask, tell, no_attach, key, mark_ready)
    finally:
        if not successful:
            restore_files()


def _probe(
    box: RemoteBox,
    runner: Runner,
    home: Path,
    ask: Ask,
    tell: Tell,
    no_attach: bool,
    key: Path,
    mark_ready: Callable[[], None],
) -> int:
    installed_key = False
    ssh = runner.run(
        ["ssh", "-o", "ForwardAgent=no", "-o", "BatchMode=yes", f"cao-{box.name}", "true"]
    )
    if ssh.returncode and "publickey" in f"{ssh.stdout}\n{ssh.stderr}".lower():
        unencrypted = runner.run(["ssh-keygen", "-y", "-P", "", "-f", str(key)])
        if unencrypted.returncode:
            agent = runner.run(["ssh-add", "-L"])
            public_path = key.with_suffix(".pub")
            if public_path.exists():
                public_key = parse_public_key(public_path.read_text(encoding="utf-8"))
                loaded = agent.returncode == 0 and any(
                    line.split()[:2] == public_key.split()[:2] for line in agent.stdout.splitlines()
                )
                if not loaded:
                    tell(f"FIX  ssh key: unlock {key.name} with ssh-add before connecting")
                    return 1
        public_path = home / ".ssh" / f"cao-{box.name}_ed25519.pub"
        if not public_path.exists():
            tell(f"FIX  ssh key: public key {public_path.name} is missing")
            return 1
        public_key = parse_public_key(public_path.read_text(encoding="utf-8"))
        tell(f"BOX_SSH_PUBLIC_KEY={public_key}")
        action = f"Install SSH public key for {box.user} through SSM Run Command"
        tell(action)
        if not ask(action):
            return 1
        try:
            install_public_key(box, runner, home)
        except ConnectError as exc:
            tell(f"FIX  ssh key: {exc}")
            return 1
        installed_key = True
        ssh = runner.run(
            ["ssh", "-o", "ForwardAgent=no", "-o", "BatchMode=yes", f"cao-{box.name}", "true"]
        )
    if ssh.returncode:
        if installed_key:
            tell("FIX  ssh-connect: SSH connection failed")
        if any(
            marker in f"{ssh.stdout}\n{ssh.stderr}".lower()
            for marker in ("host key verification failed", "remote host identification has changed")
        ):
            tell(
                "FIX  ssh: host key verification failed; verify the changed key and rerun with --rekey"
            )
        tell("FIX  ssh: connection failed")
        return 1
    mark_ready()
    final_checks = check_box(box, runner, home)
    if installed_key:
        for check in final_checks:
            if check.name == "ssh-connect" and check.status == "OK":
                tell(check.rendered())
    if any(check.status == "FIX" for check in final_checks):
        for check in final_checks:
            if check.status == "FIX":
                tell(check.rendered())
        return 1
    return _finish_connect(box, runner, tell, no_attach)
