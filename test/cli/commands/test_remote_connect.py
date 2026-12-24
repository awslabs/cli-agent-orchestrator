"""Consent, SSH-file and argv tests for ``cao remote connect``."""

from __future__ import annotations

import json
import os
import shlex
import shutil
import stat
import subprocess
from pathlib import Path
from typing import Sequence

import pytest
from click.testing import CliRunner

from cli_agent_orchestrator.cli.main import cli
from cli_agent_orchestrator.services.remote.connect import (
    ConnectError,
    _check_ssh_config,
    _existing_user,
    _fingerprint,
    _run_command,
    attach_argv,
    connect,
    ensure_host_key,
    has_ssh_artifacts,
    install_public_key,
    parse_host_key,
    parse_public_key,
    remove_ssh_artifacts,
    update_ssh_config,
)
from cli_agent_orchestrator.services.remote.registry import RemoteBox
from cli_agent_orchestrator.services.remote.runner import RunResult


class FakeRunner:
    def __init__(self) -> None:
        self.argv: list[tuple[str, ...]] = []
        self.interactive: list[tuple[str, ...]] = []

    def run(self, argv: Sequence[str], timeout: float = 15.0) -> RunResult:
        del timeout
        command = tuple(argv)
        self.argv.append(command)
        if "send-command" in command:
            return RunResult(0, json.dumps({"Command": {"CommandId": "cmd-1"}}))
        if "get-command-invocation" in command:
            return RunResult(
                0,
                json.dumps(
                    {
                        "Status": "Success",
                        "StandardOutputContent": "ssh-ed25519 c2FmZS1rZXk=\n",
                    }
                ),
            )
        if command == ("aws", "--version"):
            return RunResult(0, "aws-cli/2.1")
        if command == ("aws", "configure", "list-profiles"):
            return RunResult(0, "work\n")
        if command[:3] == ("aws", "ec2", "describe-instances"):
            return RunResult(0, "running\n")
        if command[:3] == ("aws", "ssm", "describe-instance-information"):
            return RunResult(0, "Online\n")
        return RunResult(0, "herdr 1.0")

    def run_interactive(self, argv: Sequence[str]) -> RunResult:
        self.interactive.append(tuple(argv))
        return RunResult(0)


class CheckRunner(FakeRunner):
    def __init__(self, box: RemoteBox, home, login_valid=True) -> None:
        super().__init__()
        self.box = box
        self.home = home
        self.login_valid = login_valid

    def run(self, argv: Sequence[str], timeout: float = 15.0) -> RunResult:
        command = tuple(argv)
        if not self.login_valid and command[:3] in (
            ("aws", "ec2", "describe-instances"),
            ("aws", "ssm", "describe-instance-information"),
        ):
            self.argv.append(command)
            return RunResult(1, stderr="expired token")
        if command == ("aws", "sts", "get-caller-identity", "--profile", self.box.aws_profile):
            self.argv.append(command)
            return RunResult(0 if self.login_valid else 1)
        if command[:4] == ("ssh", "-o", "ForwardAgent=no", "-G"):
            self.argv.append(command)
            configured = (self.home / ".ssh" / "config").exists()
            key = self.home / ".ssh" / f"cao-{self.box.name}_ed25519"
            return RunResult(
                0,
                (
                    f"hostname {self.box.instance_id if configured else self.box.name}\n"
                    f"identityfile {key}\n"
                ),
            )
        if command == ("aws", "--version"):
            self.argv.append(command)
            return RunResult(0, "aws-cli/2.17")
        return super().run(argv, timeout)

    def run_interactive(self, argv: Sequence[str]) -> RunResult:
        if argv[:3] == ["aws", "sso", "login"]:
            self.login_valid = True
        if argv[0] == "ssh-keygen":
            key = self.home / ".ssh" / f"cao-{self.box.name}_ed25519"
            key.write_text("private", encoding="utf-8")
        return super().run_interactive(argv)


@pytest.fixture
def box() -> RemoteBox:
    return RemoteBox("box-1", "i-0123456789abcdef", "us-east-1", "work")


def test_managed_hosts_disable_update_host_keys_even_with_global_yes(box, tmp_path):
    binary = shutil.which("ssh")
    if binary is None:
        pytest.skip("OpenSSH client unavailable")
    config = tmp_path / ".ssh" / "config"
    config.parent.mkdir()
    config.write_text("Host *\n  UpdateHostKeys yes\n  HashKnownHosts no\n", encoding="utf-8")
    update_ssh_config(box, tmp_path)
    for alias in ("cao-box-1", "cao-box-1-dash"):
        result = subprocess.run(
            [binary, "-G", "-F", str(config), alias],
            capture_output=True,
            text=True,
            check=True,
            timeout=5,
        )
        assert "updatehostkeys false" in result.stdout.lower()


def test_config_create_update_idempotence_backup_mode_and_preservation(box, tmp_path):
    ssh = tmp_path / ".ssh"
    ssh.mkdir()
    config = ssh / "config"
    original = "Host personal\r\n  HostName example.test\r\n"
    config.write_text(original, encoding="utf-8", newline="")
    assert update_ssh_config(box, tmp_path)
    with config.open(encoding="utf-8", newline="") as handle:
        first = handle.read()
    assert first.endswith(original)
    assert "Host cao-box-1" in first
    assert "Host cao-box-1-dash" in first
    assert "\r\n" in first
    with (ssh / "config.cao-backup").open(encoding="utf-8", newline="") as handle:
        assert handle.read() == original
    assert stat.S_IMODE(config.stat().st_mode) == 0o600
    assert not update_ssh_config(box, tmp_path)
    with config.open(encoding="utf-8", newline="") as handle:
        assert handle.read() == first


def test_config_without_trailing_newline_is_preserved(box, tmp_path):
    ssh = tmp_path / ".ssh"
    ssh.mkdir()
    config = ssh / "config"
    config.write_text("Host personal\n  User me", encoding="utf-8")
    update_ssh_config(box, tmp_path)
    assert config.read_text(encoding="utf-8").endswith("Host personal\n  User me")


def test_two_boxes_keep_separate_managed_markers(box, tmp_path):
    other = RemoteBox("box-2", box.instance_id, box.region, box.aws_profile)
    config = tmp_path / ".ssh" / "config"
    update_ssh_config(box, tmp_path)
    update_ssh_config(other, tmp_path)
    assert update_ssh_config(box, tmp_path)
    assert not update_ssh_config(box, tmp_path)
    assert remove_ssh_artifacts(box, tmp_path)
    assert "Host cao-box-2" in config.read_text(encoding="utf-8")


def test_global_options_cannot_override_managed_trust(box, tmp_path):
    config = tmp_path / ".ssh" / "config"
    config.parent.mkdir()
    original = (
        "ForwardAgent yes\nForwardX11 yes\nStrictHostKeyChecking no\n"
        "UserKnownHostsFile /tmp/other\nHost personal\n  User me\n"
    )
    config.write_text(original, encoding="utf-8")
    update_ssh_config(box, tmp_path)
    content = config.read_text(encoding="utf-8")
    assert content.endswith(original)
    assert content.index("Host *\n") < content.index(original)
    assert "  ForwardX11 no\n" in content
    if shutil.which("ssh"):
        output = subprocess.run(
            ["ssh", "-G", "-F", str(config), "cao-box-1"],
            capture_output=True,
            text=True,
            check=True,
        ).stdout.lower()
        assert "forwardagent no\n" in output
        assert "forwardx11 no\n" in output
        assert "stricthostkeychecking true\n" in output
        assert "cao_known_hosts" in next(
            line for line in output.splitlines() if line.startswith("userknownhostsfile ")
        )


def test_managed_blocks_force_identities_only(box, tmp_path):
    update_ssh_config(box, tmp_path)
    config = tmp_path / ".ssh" / "config"
    assert "  IdentitiesOnly yes\n" in config.read_text(encoding="utf-8")
    if shutil.which("ssh"):
        output = subprocess.run(
            ["ssh", "-G", "-F", str(config), "cao-box-1"],
            capture_output=True,
            text=True,
            check=True,
        ).stdout.lower()
        assert "identitiesonly yes\n" in output


@pytest.mark.parametrize("separator", ["\x0c", "\r", "\u2028"])
def test_config_markers_do_not_start_after_non_lf_line_breaks(box, tmp_path, separator):
    config = tmp_path / ".ssh" / "config"
    config.parent.mkdir()
    original = (
        f"# note{separator}# >>> cao remote: cao-box-1 (managed by CAO; edits are replaced) >>>\n"
        "Host personal\n  User me\n"
    )
    config.write_bytes(original.encode("utf-8"))
    assert update_ssh_config(box, tmp_path)
    content = config.read_bytes().decode("utf-8")
    assert f"# note{separator}# >>> cao remote:" in content
    assert content.endswith("Host personal\n  User me\n")


@pytest.mark.parametrize("separator", ["\x0c", "\r", "\u2028"])
def test_config_markers_inside_managed_region_ignore_non_lf_line_breaks(box, tmp_path, separator):
    ssh = tmp_path / ".ssh"
    ssh.mkdir()
    config = ssh / "config"
    update_ssh_config(box, tmp_path)
    managed = config.read_bytes().decode("utf-8")
    end_marker = "# <<< cao remote: cao-box-1 "
    index = managed.index(end_marker)
    fake = (
        f"# note{separator}# >>> cao remote: cao-box-1 (managed by CAO; edits are replaced) >>>\n"
    )
    injected = managed[:index] + fake + managed[index:]
    config.write_bytes(injected.encode("utf-8"))
    assert update_ssh_config(box, tmp_path)
    assert "note" not in config.read_bytes().decode("utf-8")
    config.write_bytes(injected.encode("utf-8"))
    assert remove_ssh_artifacts(box, tmp_path)
    assert config.read_bytes() == b""


def test_dashboard_forward_is_loopback_even_with_global_gatewayports(box, tmp_path, monkeypatch):
    if not shutil.which("ssh"):
        pytest.skip("OpenSSH is required")
    monkeypatch.setenv("HOME", str(tmp_path))
    config = tmp_path / ".ssh" / "config"
    config.parent.mkdir()
    config.write_text("GatewayPorts yes\nHost personal\n  User me\n", encoding="utf-8")
    update_ssh_config(box, tmp_path)
    result = subprocess.run(
        ["ssh", "-G", "-F", str(config), "cao-box-1-dash"],
        capture_output=True,
        text=True,
        check=True,
    )
    assert "gatewayports no\n" in result.stdout.lower()
    assert "localforward [127.0.0.1]:19889 [127.0.0.1]:9889\n" in result.stdout.lower()


def test_symlink_config_keeps_target_and_link(box, tmp_path):
    ssh = tmp_path / ".ssh"
    ssh.mkdir()
    target = tmp_path / "dotfiles" / "ssh-config"
    target.parent.mkdir()
    target.write_text("Host personal\n  User me\n", encoding="utf-8")
    config = ssh / "config"
    config.symlink_to(target)
    update_ssh_config(box, tmp_path)
    assert config.is_symlink()
    assert "Host cao-box-1" in target.read_text(encoding="utf-8")
    remove_ssh_artifacts(box, tmp_path)
    assert config.is_symlink()
    assert target.read_text(encoding="utf-8") == "Host personal\n  User me\n"


def test_declined_pin_does_not_write_config(box, tmp_path, monkeypatch):
    monkeypatch.setattr("cli_agent_orchestrator.services.remote.connect.check_box", lambda *_: [])
    ssh = tmp_path / ".ssh"
    ssh.mkdir()
    config = ssh / "config"
    config.write_text("Host personal\n", encoding="utf-8")
    result = connect(
        box,
        FakeRunner(),
        tmp_path,
        lambda action: not action.startswith("Read the host key"),
        lambda _: None,
    )
    assert result == 1
    assert config.read_text(encoding="utf-8") == "Host personal\n"


def test_pin_is_rolled_back_when_config_write_fails(box, tmp_path, monkeypatch):
    monkeypatch.setattr("cli_agent_orchestrator.services.remote.connect.check_box", lambda *_: [])
    from cli_agent_orchestrator.services.remote import connect as writer

    original_write = writer._atomic_write
    config = tmp_path / ".ssh" / "config"
    config.parent.mkdir()
    config.write_text("Host personal\n", encoding="utf-8")

    def fail_config(path, content):
        if path == config:
            raise OSError("config write failed")
        original_write(path, content)

    monkeypatch.setattr(writer, "_atomic_write", fail_config)
    runner = FakeRunner()
    with pytest.raises(OSError, match="config write failed"):
        connect(box, runner, tmp_path, lambda _: True, lambda _: None)
    assert any("send-command" in command for command in runner.argv)
    assert config.read_text(encoding="utf-8") == "Host personal\n"
    assert not (config.parent / "cao_known_hosts").exists()


def test_config_backup_restored_after_late_write_failure(box, tmp_path, monkeypatch):
    monkeypatch.setattr("cli_agent_orchestrator.services.remote.connect.check_box", lambda *_: [])
    from cli_agent_orchestrator.services.remote import connect as writer

    config = tmp_path / ".ssh" / "config"
    config.parent.mkdir()
    config.write_text("Host personal\n", encoding="utf-8")
    original_update = writer.update_ssh_config

    def write_then_fail(*args, **kwargs):
        original_update(*args, **kwargs)
        raise OSError("late write failure")

    monkeypatch.setattr(writer, "update_ssh_config", write_then_fail)
    with pytest.raises(OSError, match="late write failure"):
        connect(box, FakeRunner(), tmp_path, lambda _: True, lambda _: None)
    assert config.read_text(encoding="utf-8") == "Host personal\n"
    assert not (config.parent / "cao_known_hosts").exists()


def test_config_write_does_not_require_chmod_after_replace(box, tmp_path, monkeypatch):
    from cli_agent_orchestrator.services.remote import connect as writer

    monkeypatch.setattr(writer, "check_box", lambda *_: [])
    config = tmp_path / ".ssh" / "config"
    config.parent.mkdir()
    config.write_text("Host personal\n", encoding="utf-8")
    original_chmod = writer.os.chmod

    def fail_config_chmod(path, mode):
        if path == config:
            raise PermissionError("post-replace chmod failed")
        original_chmod(path, mode)

    monkeypatch.setattr(writer.os, "chmod", fail_config_chmod)
    assert connect(box, FakeRunner(), tmp_path, lambda _: True, lambda _: None, no_attach=True) == 0
    assert "Host cao-box-1" in config.read_text(encoding="utf-8")
    assert stat.S_IMODE(config.stat().st_mode) == 0o600
    assert (config.parent / "cao_known_hosts").exists()


def test_edit_before_config_write_is_not_overwritten(box, tmp_path, monkeypatch):
    from cli_agent_orchestrator.services.remote import connect as writer

    config = tmp_path / ".ssh" / "config"
    config.parent.mkdir()
    config.write_text("Host initial\n", encoding="utf-8")
    original_insert = writer._prepend_managed_blocks

    def edit_during_update(content, block):
        config.write_text("Host concurrent\n", encoding="utf-8")
        return original_insert(content, block)

    monkeypatch.setattr(writer, "_prepend_managed_blocks", edit_during_update)
    with pytest.raises(ConnectError, match="SSH config changed during update"):
        update_ssh_config(box, tmp_path)
    assert config.read_text(encoding="utf-8") == "Host concurrent\n"
    assert not config.with_name("config.cao-backup").exists()


def test_config_edit_during_pin_survives_failed_update(box, tmp_path, monkeypatch):
    from cli_agent_orchestrator.services.remote import connect as writer

    monkeypatch.setattr(writer, "check_box", lambda *_: [])
    config = tmp_path / ".ssh" / "config"
    config.parent.mkdir()
    config.write_text("Host initial\n", encoding="utf-8")
    original_pin = writer.ensure_host_key

    def edit_during_pin(*args):
        result = original_pin(*args)
        config.write_text("Host edited\n", encoding="utf-8")
        return result

    monkeypatch.setattr(writer, "ensure_host_key", edit_during_pin)
    monkeypatch.setattr(
        writer, "update_ssh_config", lambda *_, **__: (_ for _ in ()).throw(OSError("no write"))
    )
    with pytest.raises(OSError, match="no write"):
        connect(box, FakeRunner(), tmp_path, lambda _: True, lambda _: None)
    assert config.read_text(encoding="utf-8") == "Host edited\n"


def test_rollback_restores_edit_made_during_pin(box, tmp_path, monkeypatch):
    from cli_agent_orchestrator.services.remote import connect as writer

    monkeypatch.setattr(writer, "check_box", lambda *_: [])
    config = tmp_path / ".ssh" / "config"
    config.parent.mkdir()
    config.write_text("Host initial\n", encoding="utf-8")
    original_pin = writer.ensure_host_key
    original_update = writer.update_ssh_config

    def edit_during_pin(*args):
        result = original_pin(*args)
        config.write_text("Host edited\n", encoding="utf-8")
        return result

    def write_then_fail(*args, **kwargs):
        original_update(*args, **kwargs)
        raise OSError("late failure")

    monkeypatch.setattr(writer, "ensure_host_key", edit_during_pin)
    monkeypatch.setattr(writer, "update_ssh_config", write_then_fail)
    with pytest.raises(OSError, match="late failure"):
        connect(box, FakeRunner(), tmp_path, lambda _: True, lambda _: None)
    assert config.read_text(encoding="utf-8") == "Host edited\n"


def test_rollback_restores_non_utf8_edit_made_during_pin(box, tmp_path, monkeypatch):
    from cli_agent_orchestrator.services.remote import connect as writer

    monkeypatch.setattr(writer, "check_box", lambda *_: [])
    monkeypatch.setattr(writer, "_check_ssh_config", lambda *_: None)
    config = tmp_path / ".ssh" / "config"
    config.parent.mkdir()
    config.write_text("Host initial\n", encoding="utf-8")
    original_pin = writer.ensure_host_key
    original_update = writer.update_ssh_config

    def edit_during_pin(*args):
        result = original_pin(*args)
        config.write_bytes(b"Host changed\n\xff")
        return result

    def write_then_fail(*args, **kwargs):
        original_update(*args, **kwargs)
        raise OSError("late failure")

    monkeypatch.setattr(writer, "ensure_host_key", edit_during_pin)
    monkeypatch.setattr(writer, "update_ssh_config", write_then_fail)
    with pytest.raises(OSError, match="late failure"):
        connect(box, FakeRunner(), tmp_path, lambda _: True, lambda _: None)
    assert config.read_bytes() == b"Host changed\n\xff"
    assert not (config.parent / "cao_known_hosts").exists()


def test_failed_update_does_not_remove_unwritten_config(box, tmp_path, monkeypatch):
    from cli_agent_orchestrator.services.remote import connect as writer

    monkeypatch.setattr(writer, "check_box", lambda *_: [])
    config = tmp_path / ".ssh" / "config"

    def create_then_fail(*args, **kwargs):
        config.write_text("Host concurrent\n", encoding="utf-8")
        raise OSError("no write")

    monkeypatch.setattr(writer, "update_ssh_config", create_then_fail)
    with pytest.raises(OSError, match="no write"):
        connect(box, FakeRunner(), tmp_path, lambda _: True, lambda _: None)
    assert config.read_text(encoding="utf-8") == "Host concurrent\n"


def test_failed_update_restores_created_config_only_if_unchanged(box, tmp_path, monkeypatch):
    from cli_agent_orchestrator.services.remote import connect as writer

    monkeypatch.setattr(writer, "check_box", lambda *_: [])
    original_update = writer.update_ssh_config
    config = tmp_path / ".ssh" / "config"

    def write_then_fail(*args, **kwargs):
        original_update(*args, **kwargs)
        raise OSError("late failure")

    monkeypatch.setattr(writer, "update_ssh_config", write_then_fail)
    with pytest.raises(OSError, match="late failure"):
        connect(box, FakeRunner(), tmp_path, lambda _: True, lambda _: None)
    assert not config.exists()


def test_failed_update_preserves_edited_new_config(box, tmp_path, monkeypatch):
    from cli_agent_orchestrator.services.remote import connect as writer

    monkeypatch.setattr(writer, "check_box", lambda *_: [])
    original_update = writer.update_ssh_config
    config = tmp_path / ".ssh" / "config"
    notices = []

    def write_edit_then_fail(*args, **kwargs):
        original_update(*args, **kwargs)
        config.write_bytes(config.read_bytes() + b"Host concurrent\n")
        raise OSError("late failure")

    monkeypatch.setattr(writer, "update_ssh_config", write_edit_then_fail)
    with pytest.raises(OSError, match="late failure"):
        connect(box, FakeRunner(), tmp_path, lambda _: True, notices.append)
    assert config.read_bytes().endswith(b"Host concurrent\n")
    assert any("changed" in notice for notice in notices)


def test_concurrent_edit_after_written_config_is_not_rolled_back(box, tmp_path, monkeypatch):
    from cli_agent_orchestrator.services.remote import connect as writer

    monkeypatch.setattr(writer, "check_box", lambda *_: [])
    original_update = writer.update_ssh_config
    config = tmp_path / ".ssh" / "config"
    config.parent.mkdir()
    config.write_text("Host initial\n", encoding="utf-8")
    notices = []

    def write_edit_then_fail(*args, **kwargs):
        original_update(*args, **kwargs)
        config.write_text("Host later edit\n", encoding="utf-8")
        raise OSError("late failure")

    monkeypatch.setattr(writer, "update_ssh_config", write_edit_then_fail)
    with pytest.raises(OSError, match="late failure"):
        connect(box, FakeRunner(), tmp_path, lambda _: True, notices.append)
    assert config.read_text(encoding="utf-8") == "Host later edit\n"
    assert any("changed" in notice for notice in notices)


def test_managed_block_routes_registered_box(box, tmp_path, monkeypatch):
    monkeypatch.setattr("cli_agent_orchestrator.services.remote.connect.check_box", lambda *_: [])
    config = tmp_path / ".ssh" / "config"
    assert connect(box, FakeRunner(), tmp_path, lambda _: True, lambda _: None, no_attach=True) == 0
    block = config.read_text(encoding="utf-8").split("# <<< cao remote: cao-box-1 ")[0]
    assert "HostName i-0123456789abcdef" in block
    assert "User cao-herdr" in block
    assert "IdentityFile ~/.ssh/cao-box-1_ed25519" in block
    proxy = next(line for line in block.splitlines() if line.strip().startswith("ProxyCommand "))
    assert "--profile work" in proxy
    assert "--region us-east-1" in proxy


@pytest.mark.parametrize("invalid", [False, True])
def test_remove_reports_ssh_cleanup_errors(box, tmp_path, monkeypatch, invalid):
    from cli_agent_orchestrator.services.remote import registry

    monkeypatch.setattr(registry, "CAO_HOME_DIR", tmp_path / "cao")
    monkeypatch.setattr("cli_agent_orchestrator.cli.commands.remote.Path.home", lambda: tmp_path)
    registry.save(box)
    config = tmp_path / ".ssh" / "config"
    config.parent.mkdir()
    if invalid:
        config.write_bytes(b"\xff")
    else:
        config.write_text(
            "# >>> cao remote: cao-box-1 (managed by CAO; edits are replaced) >>>\n",
            encoding="utf-8",
        )
    result = CliRunner().invoke(cli, ["remote", "remove", box.name, "--yes"])
    assert result.exit_code == (0 if invalid else 1)
    assert "Traceback" not in result.output
    if invalid:
        assert "Removed remote box" in result.output
    else:
        assert result.output.count("SSH config has") == 1
    if not invalid:
        assert registry.load(box.name) == box


def test_remove_unreadable_config_still_unregisters(box, tmp_path, monkeypatch):
    from cli_agent_orchestrator.services.remote import registry

    monkeypatch.setattr(registry, "CAO_HOME_DIR", tmp_path / "cao")
    monkeypatch.setattr("cli_agent_orchestrator.cli.commands.remote.Path.home", lambda: tmp_path)
    registry.save(box)
    config = tmp_path / ".ssh" / "config"
    config.mkdir(parents=True)
    result = CliRunner().invoke(cli, ["remote", "remove", box.name, "--yes"])
    assert result.exit_code == 0
    assert "could not be checked" in result.output
    assert "config" in result.output
    assert not registry.path_for(box.name).exists()


def test_remove_latin1_managed_block_preserves_other_bytes(box, tmp_path, monkeypatch):
    from cli_agent_orchestrator.services.remote import registry

    monkeypatch.setattr(registry, "CAO_HOME_DIR", tmp_path / "cao")
    monkeypatch.setattr("cli_agent_orchestrator.cli.commands.remote.Path.home", lambda: tmp_path)
    registry.save(box)
    config = tmp_path / ".ssh" / "config"
    update_ssh_config(box, tmp_path)
    config.write_bytes(config.read_bytes() + b"Host example\n  # caf\xe9\n")
    result = CliRunner().invoke(cli, ["remote", "remove", box.name, "--yes"])
    assert result.exit_code == 0
    assert config.read_bytes() == b"Host example\n  # caf\xe9\n"
    assert not registry.path_for(box.name).exists()


@pytest.mark.parametrize("fail_health", [False, True])
def test_cli_connect_exits_nonzero_on_decline_or_final_health_failure(
    box, tmp_path, monkeypatch, fail_health
):
    from cli_agent_orchestrator.services.remote import registry

    monkeypatch.setattr(registry, "CAO_HOME_DIR", tmp_path / "cao")
    monkeypatch.setattr("cli_agent_orchestrator.cli.commands.remote.Path.home", lambda: tmp_path)
    registry.save(box)
    runner = CheckRunner(box, tmp_path)
    original_run = runner.run

    def health_failure(argv, timeout=15.0):
        if fail_health and "http://127.0.0.1:9889/health" in argv:
            return RunResult(1, stderr="example health failure")
        return original_run(argv, timeout)

    monkeypatch.setattr(runner, "run", health_failure)
    monkeypatch.setattr("cli_agent_orchestrator.cli.commands.remote.Runner", lambda: runner)
    arguments = ["remote", "connect", box.name, "--no-attach"]
    if fail_health:
        arguments.append("--yes")
    result = CliRunner().invoke(cli, arguments, input="n\n")
    assert result.exit_code == 1
    assert "Ready:" not in result.output
    if fail_health:
        assert "FIX  cao-server /health:" in result.output
        assert any("true" in argv and argv[0] == "ssh" for argv in runner.argv)
    else:
        assert not runner.interactive


def test_missing_ssh_blocks_connect_before_changes(box, tmp_path):
    runner = CheckRunner(box, tmp_path)
    original_run = runner.run

    def missing_ssh(argv, timeout=15.0):
        if tuple(argv) == ("ssh", "-o", "ForwardAgent=no", "-V"):
            return RunResult(1, stderr="not installed")
        return original_run(argv, timeout)

    runner.run = missing_ssh
    messages = []
    assert connect(box, runner, tmp_path, lambda _: True, messages.append, no_attach=True) == 1
    assert any("install OpenSSH" in message for message in messages)
    assert not (tmp_path / ".ssh").exists()
    assert not runner.interactive
    assert not any("send-command" in argv for argv in runner.argv)


def test_ssm_failed_invocation_reports_stderr_and_response_code(box):
    runner = FakeRunner()
    original_run = runner.run

    def failed(argv, timeout=15.0):
        if "get-command-invocation" in argv:
            return RunResult(
                0,
                json.dumps(
                    {
                        "Status": "Failed",
                        "ResponseCode": 23,
                        "StandardErrorContent": "example failure",
                    }
                ),
            )
        return original_run(argv, timeout)

    runner.run = failed
    with pytest.raises(ConnectError, match="example failure.*23|23.*example failure"):
        _run_command(runner, box, "true")


@pytest.mark.parametrize("stage", ["send-command", "get-command-invocation", "failed-invocation"])
def test_ssm_error_stderr_is_printable_and_capped(box, stage):
    runner = FakeRunner()
    original_run = runner.run
    hostile = "\x1b]0;pwned\x07\x1b[2J" + "X" * 5000

    def failure(argv, timeout=15.0):
        if stage == "send-command" and "send-command" in argv:
            return RunResult(1, stderr=hostile)
        if "get-command-invocation" in argv:
            if stage == "get-command-invocation":
                return RunResult(1, stderr=hostile)
            if stage == "failed-invocation":
                return RunResult(
                    0,
                    json.dumps(
                        {"Status": "Failed", "ResponseCode": 23, "StandardErrorContent": hostile}
                    ),
                )
        return original_run(argv, timeout)

    runner.run = failure
    with pytest.raises(ConnectError) as error:
        _run_command(runner, box, "true")
    message = str(error.value)
    assert "\x1b" not in message and "\x07" not in message
    assert all(character == "\t" or " " <= character <= "~" for character in message)
    assert message.endswith("X" * 10)
    assert message.count("X") <= 300


@pytest.mark.parametrize("cancel_code", [0, 254])
def test_ssm_deadline_cancels_command_and_limits_delivery(box, monkeypatch, cancel_code):
    import cli_agent_orchestrator.services.remote.connect as writer

    runner = FakeRunner()
    original_run = runner.run
    commands = []

    def pending(argv, timeout=15.0):
        commands.append(tuple(argv))
        if "get-command-invocation" in argv:
            return RunResult(0, json.dumps({"Status": "InProgress"}))
        if "cancel-command" in argv:
            return RunResult(cancel_code, stderr="AccessDenied: ssm:CancelCommand")
        return original_run(argv, timeout)

    runner.run = pending
    monkeypatch.setattr(writer.time, "sleep", lambda _: None)
    with pytest.raises(ConnectError, match="SSM Run Command timed out") as error:
        _run_command(runner, box, "true", timeout=0.01)
    expected = "cancellation requested" if cancel_code == 0 else "cancellation failed: 254"
    assert expected in str(error.value)
    assert any("--timeout-seconds" in command for command in commands if "send-command" in command)
    assert any("cancel-command" in command and "cmd-1" in command for command in commands)


def test_ssm_missing_command_id_is_clear(box):
    runner = FakeRunner()
    runner.run = lambda argv, timeout=15.0: RunResult(0, "{}")
    with pytest.raises(ConnectError, match="could not obtain SSM command id"):
        _run_command(runner, box, "true")


def test_ssm_invalid_invocation_json_is_clear(box):
    runner = FakeRunner()
    original_run = runner.run

    def invalid_json(argv, timeout=15.0):
        if "get-command-invocation" in argv:
            return RunResult(0, "not json")
        return original_run(argv, timeout)

    runner.run = invalid_json
    with pytest.raises(ConnectError, match="SSM returned invalid command output"):
        _run_command(runner, box, "true")


def test_ssm_deadline_cancel_exception_is_reported(box, monkeypatch):
    import cli_agent_orchestrator.services.remote.connect as writer

    runner = FakeRunner()
    original_run = runner.run

    def cancel_raises(argv, timeout=15.0):
        if "get-command-invocation" in argv:
            return RunResult(0, json.dumps({"Status": "InProgress"}))
        if "cancel-command" in argv:
            raise OSError("cancel failed")
        return original_run(argv, timeout)

    runner.run = cancel_raises
    monkeypatch.setattr(writer.time, "sleep", lambda _: None)
    with pytest.raises(ConnectError, match="cancellation failed: exception"):
        _run_command(runner, box, "true", timeout=0.01)


def test_encrypted_key_prompts_for_agent_not_install(box, tmp_path, monkeypatch):
    monkeypatch.setattr("cli_agent_orchestrator.services.remote.connect.check_box", lambda *_: [])
    key = tmp_path / ".ssh" / "cao-box-1_ed25519"
    key.parent.mkdir()
    key.write_text("encrypted", encoding="utf-8")
    key.with_suffix(".pub").write_text("ssh-ed25519 cHVibGljLWtleQ== test", encoding="utf-8")
    runner = FakeRunner()
    original_run = runner.run

    def encrypted(argv, timeout=15.0):
        if argv[:2] == ["ssh-keygen", "-y"]:
            return RunResult(255, stderr="incorrect passphrase")
        if argv[0] == "ssh" and "true" in argv:
            return RunResult(255, stderr="Permission denied (publickey).")
        return original_run(argv, timeout)

    monkeypatch.setattr(runner, "run", encrypted)
    messages = []
    assert connect(box, runner, tmp_path, lambda _: True, messages.append) == 1
    assert any("ssh-add" in message for message in messages)
    assert not any("Install SSH public key" in message for message in messages)


def test_connect_real_checks_gate_expired_login(box, tmp_path):
    runner = CheckRunner(box, tmp_path, login_valid=False)
    messages = []
    assert connect(box, runner, tmp_path, lambda _: False, messages.append, no_attach=True) == 1
    assert any(message.startswith("FIX  aws-login:") for message in messages)
    assert runner.interactive == []
    assert not (tmp_path / ".ssh" / "config").exists()


def test_connect_real_checks_apply_setup_and_recheck(box, tmp_path):
    runner = CheckRunner(box, tmp_path)
    messages = []
    assert connect(box, runner, tmp_path, lambda _: True, messages.append, no_attach=True) == 0
    assert any(message.startswith("FIX  ssh-config:") for message in messages)
    assert any(message == "Ready:" for message in messages)
    assert (
        sum(command[:4] == ("ssh", "-o", "ForwardAgent=no", "-G") for command in runner.argv) >= 2
    )


def test_expired_login_is_offered_before_instance_and_ssm_gate(box, tmp_path):
    runner = CheckRunner(box, tmp_path, login_valid=False)
    actions = []

    def consent(action):
        actions.append(action)
        return True

    messages = []
    assert connect(box, runner, tmp_path, consent, messages.append, no_attach=True) == 0
    assert actions[0].startswith("Run aws sso login")
    assert runner.interactive[0][:3] == ("aws", "sso", "login")
    assert any(message.startswith("FIX  instance:") for message in messages)
    assert any(message.startswith("OK   instance:") for message in messages)
    assert any(message == "Ready:" for message in messages)


def test_expired_login_recheck_still_blocks_failed_instance(box, tmp_path):
    runner = CheckRunner(box, tmp_path, login_valid=False)
    original_run = runner.run

    def still_down(argv, timeout=15.0):
        if argv[:3] == ["aws", "ec2", "describe-instances"]:
            return RunResult(1, stderr="instance unavailable")
        return original_run(argv, timeout)

    runner.run = still_down
    actions = []
    assert (
        connect(
            box, runner, tmp_path, lambda action: actions.append(action) or True, lambda _: None
        )
        == 1
    )
    assert len(actions) == 1 and actions[0].startswith("Run aws sso login")
    assert not (tmp_path / ".ssh" / "config").exists()


def test_pinned_host_skips_root_ssm_read(box, tmp_path):
    ssh = tmp_path / ".ssh"
    ssh.mkdir()
    (ssh / "cao_known_hosts").write_text("cao-box-1 ssh-ed25519 c2FmZS1rZXk=\n", encoding="utf-8")
    runner = CheckRunner(box, tmp_path)
    assert connect(box, runner, tmp_path, lambda _: True, lambda _: None, no_attach=True) == 0
    assert not any("send-command" in command for command in runner.argv)
    runner.argv.clear()
    assert (
        connect(box, runner, tmp_path, lambda _: True, lambda _: None, no_attach=True, rekey=True)
        == 0
    )
    assert any("send-command" in command for command in runner.argv)


def test_current_config_and_pin_ask_nothing(box, tmp_path, monkeypatch):
    monkeypatch.setattr("cli_agent_orchestrator.services.remote.connect.check_box", lambda *_: [])
    ssh = tmp_path / ".ssh"
    ssh.mkdir()
    (ssh / f"cao-{box.name}_ed25519").write_text("private", encoding="utf-8")
    update_ssh_config(box, tmp_path)
    (ssh / "cao_known_hosts").write_text("cao-box-1 ssh-ed25519 c2FmZS1rZXk=\n", encoding="utf-8")
    actions = []

    def ask(action):
        actions.append(action)
        return True

    assert connect(box, FakeRunner(), tmp_path, ask, lambda _: None, no_attach=True) == 0
    assert actions == []


def test_unchanged_pin_does_not_prompt_for_ssm(box, tmp_path, monkeypatch):
    monkeypatch.setattr("cli_agent_orchestrator.services.remote.connect.check_box", lambda *_: [])
    ssh = tmp_path / ".ssh"
    ssh.mkdir()
    (ssh / f"cao-{box.name}_ed25519").write_text("private", encoding="utf-8")
    (ssh / "cao_known_hosts").write_text("cao-box-1 ssh-ed25519 c2FmZS1rZXk=\n", encoding="utf-8")
    actions = []

    def ask(action):
        actions.append(action)
        return True

    assert connect(box, FakeRunner(), tmp_path, ask, lambda _: None, no_attach=True) == 0
    assert actions == [f"Update managed SSH entries for cao-{box.name}"]


def test_current_config_only_prompts_to_pin(box, tmp_path, monkeypatch):
    monkeypatch.setattr("cli_agent_orchestrator.services.remote.connect.check_box", lambda *_: [])
    ssh = tmp_path / ".ssh"
    ssh.mkdir()
    (ssh / f"cao-{box.name}_ed25519").write_text("private", encoding="utf-8")
    update_ssh_config(box, tmp_path)
    actions = []

    def ask(action):
        actions.append(action)
        return True

    assert connect(box, FakeRunner(), tmp_path, ask, lambda _: None, no_attach=True) == 0
    assert actions == [
        f"Read the host key of cao-{box.name} as root through SSM Run Command "
        "and pin it in ~/.ssh/cao_known_hosts"
    ]


def test_rekey_prompt_says_the_key_is_read_to_check_the_pin(box, tmp_path, monkeypatch):
    monkeypatch.setattr("cli_agent_orchestrator.services.remote.connect.check_box", lambda *_: [])
    ssh = tmp_path / ".ssh"
    ssh.mkdir()
    (ssh / f"cao-{box.name}_ed25519").write_text("private", encoding="utf-8")
    update_ssh_config(box, tmp_path)
    (ssh / "cao_known_hosts").write_text("cao-box-1 ssh-ed25519 c2FmZS1rZXk=\n", encoding="utf-8")
    actions = []

    def ask(action):
        actions.append(action)
        return True

    runner = FakeRunner()
    assert connect(box, runner, tmp_path, ask, lambda _: None, no_attach=True, rekey=True) == 0
    assert actions == [
        f"Read the host key of cao-{box.name} as root through SSM Run Command "
        "to check its pin in ~/.ssh/cao_known_hosts"
    ]
    assert any("send-command" in command for command in runner.argv)


def test_ready_rerun_skips_probe_and_final_checks(box, tmp_path):
    ssh = tmp_path / ".ssh"
    ssh.mkdir()
    (ssh / f"cao-{box.name}_ed25519").write_text("private", encoding="utf-8")
    update_ssh_config(box, tmp_path)
    (ssh / "cao_known_hosts").write_text("cao-box-1 ssh-ed25519 c2FmZS1rZXk=\n", encoding="utf-8")
    runner = CheckRunner(box, tmp_path)
    messages = []
    assert connect(box, runner, tmp_path, lambda _: True, messages.append, no_attach=True) == 0
    assert sum(command[0] == "ssh" and "true" in command for command in runner.argv) == 1
    assert "Ready:" in messages


def _ready_box_with_failing_first_check(box, tmp_path, stderr):
    ssh = tmp_path / ".ssh"
    ssh.mkdir()
    (ssh / f"cao-{box.name}_ed25519").write_text("private", encoding="utf-8")
    (ssh / f"cao-{box.name}_ed25519.pub").write_text(
        "ssh-ed25519 cHVibGljLWtleQ== workstation\n", encoding="utf-8"
    )
    update_ssh_config(box, tmp_path)
    (ssh / "cao_known_hosts").write_text("cao-box-1 ssh-ed25519 c2FmZS1rZXk=\n", encoding="utf-8")
    runner = CheckRunner(box, tmp_path)
    original_run = runner.run
    original_interactive = runner.run_interactive
    events: list[str] = []
    installed = False

    def run(argv, timeout=15.0):
        nonlocal installed
        command = tuple(argv)
        if "send-command" in command and "authorized_keys" in " ".join(command):
            installed = True
        if command[0] == "ssh" and "true" in command:
            runner.argv.append(command)
            events.append("probe" if command[2] == "ForwardAgent=no" else "first-check")
            return RunResult(0 if installed else 255, stderr=stderr)
        return original_run(argv, timeout)

    def run_interactive(argv):
        if list(argv) == attach_argv(box):
            events.append("attach")
        return original_interactive(argv)

    runner.run = run
    runner.run_interactive = run_interactive
    return runner, events, lambda: installed


def test_ready_rerun_with_publickey_failure_probes_and_offers_install(box, tmp_path):
    runner, events, installed = _ready_box_with_failing_first_check(
        box, tmp_path, "Permission denied (publickey)."
    )
    actions = []

    def ask(action):
        actions.append(action)
        return True

    assert connect(box, runner, tmp_path, ask, lambda _: None) == 0
    assert actions == [f"Install SSH public key for {box.user} through SSM Run Command"]
    assert installed()
    assert events[:2] == ["first-check", "probe"]
    assert events[-1] == "attach" and events.count("attach") == 1


@pytest.mark.parametrize(
    "stderr", ["Host key verification failed", "WARNING: REMOTE HOST IDENTIFICATION HAS CHANGED!"]
)
def test_ready_rerun_with_host_key_failure_probes_and_suggests_rekey(box, tmp_path, stderr):
    runner, events, installed = _ready_box_with_failing_first_check(box, tmp_path, stderr)
    messages = []
    assert connect(box, runner, tmp_path, lambda _: True, messages.append) == 1
    assert any("--rekey" in message and "verify" in message.lower() for message in messages)
    assert not any("send-command" in command for command in runner.argv)
    assert not installed()
    assert events == ["first-check", "probe"]
    assert (tmp_path / ".ssh" / "cao_known_hosts").read_text(
        encoding="utf-8"
    ) == "cao-box-1 ssh-ed25519 c2FmZS1rZXk=\n"


def test_existing_custom_user_stops_before_writing(box, tmp_path):
    ssh = tmp_path / ".ssh"
    ssh.mkdir()
    config = ssh / "config"
    original = f"Host cao-{box.name}\n  HostName {box.instance_id}\n  User custom-user\n"
    config.write_text(original, encoding="utf-8")
    (ssh / f"cao-{box.name}_ed25519").write_text("private", encoding="utf-8")
    runner = CheckRunner(box, tmp_path)
    original_run = runner.run

    def resolved_user(argv, timeout=15.0):
        result = original_run(argv, timeout)
        if tuple(argv[:4]) == ("ssh", "-o", "ForwardAgent=no", "-G"):
            first_user = "cao-herdr" if "(managed by CAO" in config.read_text() else "custom-user"
            return RunResult(0, result.stdout + f"user {first_user}\n")
        if argv[0] == "ssh" and "true" in argv and "(managed by CAO" in config.read_text():
            return RunResult(255, stderr="Permission denied (publickey).")
        return result

    runner.run = resolved_user
    messages = []
    assert connect(box, runner, tmp_path, lambda _: True, messages.append, no_attach=True) == 1
    assert any("custom-user" in line and box.user in line and "--user" in line for line in messages)
    assert config.read_text(encoding="utf-8") == original
    assert not (ssh / "cao_known_hosts").exists()


@pytest.mark.parametrize("failure", ["probe", "install"])
def test_post_write_failure_restores_config_and_pin(box, tmp_path, monkeypatch, failure):
    monkeypatch.setattr("cli_agent_orchestrator.services.remote.connect.check_box", lambda *_: [])
    ssh = tmp_path / ".ssh"
    ssh.mkdir()
    config = ssh / "config"
    original = "Host personal\n  HostName example.test\n"
    config.write_text(original, encoding="utf-8")
    known = ssh / "cao_known_hosts"
    original_pin = "other ssh-ed25519 c2FmZS1rZXk=\n"
    known.write_text(original_pin, encoding="utf-8")
    (ssh / f"cao-{box.name}_ed25519").write_text("private", encoding="utf-8")
    (ssh / f"cao-{box.name}_ed25519.pub").write_text(
        "ssh-ed25519 cHVibGljLWtleQ== workstation", encoding="utf-8"
    )
    runner = FakeRunner()
    original_run = runner.run

    def failing(argv, timeout=15.0):
        if argv[0] == "ssh" and "true" in argv:
            return RunResult(
                255,
                stderr=(
                    "Permission denied (publickey)."
                    if failure == "install"
                    else "Connection refused"
                ),
            )
        return original_run(argv, timeout)

    monkeypatch.setattr(runner, "run", failing)
    if failure == "install":

        def install_failed(*_):
            raise ConnectError("install failed")

        monkeypatch.setattr(
            "cli_agent_orchestrator.services.remote.connect.install_public_key", install_failed
        )
    messages = []
    assert connect(box, runner, tmp_path, lambda _: True, messages.append, no_attach=True) == 1
    assert config.read_text(encoding="utf-8") == original
    assert known.read_text(encoding="utf-8") == original_pin


def test_matching_existing_user_connects(box, tmp_path):
    ssh = tmp_path / ".ssh"
    ssh.mkdir()
    config = ssh / "config"
    config.write_text(
        f"Host cao-{box.name}\n  HostName {box.instance_id}\n  User {box.user}\n",
        encoding="utf-8",
    )
    (ssh / f"cao-{box.name}_ed25519").write_text("private", encoding="utf-8")
    runner = CheckRunner(box, tmp_path)
    original_run = runner.run

    def resolved_user(argv, timeout=15.0):
        result = original_run(argv, timeout)
        if tuple(argv[:4]) == ("ssh", "-o", "ForwardAgent=no", "-G"):
            return RunResult(0, result.stdout + f"user {box.user}\n")
        return result

    runner.run = resolved_user
    assert connect(box, runner, tmp_path, lambda _: True, lambda _: None, no_attach=True) == 0
    assert "(managed by CAO" in config.read_text(encoding="utf-8")
    assert (ssh / "cao_known_hosts").exists()


def test_existing_user_resolution_applies_system_config_after_host_block(
    box, tmp_path, monkeypatch
):
    binary = shutil.which("ssh")
    if binary is None:
        pytest.skip("OpenSSH client unavailable")
    ssh = tmp_path / ".ssh"
    ssh.mkdir()
    config = ssh / "config"
    config.write_text("Host other\n  User x\n", encoding="utf-8")
    update_ssh_config(box, tmp_path)
    system = tmp_path / "system-ssh-config"
    system.write_text(
        f"Host cao-{box.name}\n  HostName {box.instance_id}\n  User system-user\n",
        encoding="utf-8",
    )
    monkeypatch.setattr("cli_agent_orchestrator.services.remote.connect.SYSTEM_SSH_CONFIG", system)
    temporary = []

    class RealSshRunner:
        def run(self, argv, timeout=15.0):
            del timeout
            command = tuple(argv)
            assert command[:4] == ("ssh", "-o", "ForwardAgent=no", "-G")
            assert "-F" in command
            temporary.append(Path(command[command.index("-F") + 1]))
            result = subprocess.run(
                [binary, *command[1:]], capture_output=True, text=True, timeout=5, check=False
            )
            return RunResult(result.returncode, result.stdout, result.stderr)

    assert _existing_user(box, RealSshRunner(), tmp_path) == "system-user"
    assert temporary and all(not path.exists() for path in temporary)


def test_stale_managed_block_does_not_hide_custom_user(box, tmp_path):
    ssh = tmp_path / ".ssh"
    ssh.mkdir()
    config = ssh / "config"
    config.write_text(
        f"Host cao-{box.name}\n  HostName {box.instance_id}\n  User custom-user\n",
        encoding="utf-8",
    )
    update_ssh_config(box, tmp_path)
    before = config.read_bytes()
    (ssh / f"cao-{box.name}_ed25519").write_text("private", encoding="utf-8")
    runner = CheckRunner(box, tmp_path)
    original_run = runner.run
    temporary = []

    def resolved_user(argv, timeout=15.0):
        result = original_run(argv, timeout)
        if tuple(argv[:4]) == ("ssh", "-o", "ForwardAgent=no", "-G"):
            if "-F" in argv:
                path = Path(argv[argv.index("-F") + 1])
                temporary.append(path)
                assert "# >>> cao remote:" not in path.read_text(encoding="utf-8")
                user = "custom-user"
            else:
                user = box.user
            return RunResult(0, result.stdout + f"user {user}\n")
        return result

    runner.run = resolved_user
    messages = []
    assert connect(box, runner, tmp_path, lambda _: True, messages.append, no_attach=True) == 1
    assert any("custom-user" in message and "--user" in message for message in messages)
    assert any("Host cao-box-1 entry" in message for message in messages)
    assert config.read_bytes() == before
    assert not (ssh / "cao_known_hosts").exists()
    assert temporary and all(not path.exists() for path in temporary)


def test_stale_managed_user_resolves_from_clean_config_with_openssh(box, tmp_path):
    binary = shutil.which("ssh")
    if binary is None:
        pytest.skip("OpenSSH client unavailable")
    ssh = tmp_path / ".ssh"
    ssh.mkdir()
    config = ssh / "config"
    config.write_text(
        f"Host cao-{box.name}\n  HostName {box.instance_id}\n  User custom-user\n",
        encoding="utf-8",
    )
    update_ssh_config(box, tmp_path)
    before = config.read_bytes()
    (ssh / f"cao-{box.name}_ed25519").write_text("private", encoding="utf-8")
    runner = CheckRunner(box, tmp_path)
    original_run = runner.run
    temporary = []

    def resolve_without_managed_blocks(argv, timeout=15.0):
        if "-F" in argv:
            path = Path(argv[argv.index("-F") + 1])
            temporary.append(path)
            result = subprocess.run(
                [binary, "-G", "-F", str(path), f"cao-{box.name}"],
                capture_output=True,
                text=True,
                timeout=5,
                check=False,
            )
            return RunResult(result.returncode, result.stdout, result.stderr)
        return original_run(argv, timeout)

    runner.run = resolve_without_managed_blocks
    messages = []
    assert connect(box, runner, tmp_path, lambda _: True, messages.append, no_attach=True) == 1
    assert any("custom-user" in message and "--user" in message for message in messages)
    assert temporary and all(not path.exists() for path in temporary)
    assert config.read_bytes() == before
    assert not (ssh / "cao_known_hosts").exists()


def test_failed_ssh_config_resolution_cleans_temporary_file(box, tmp_path):
    ssh = tmp_path / ".ssh"
    ssh.mkdir()
    config = ssh / "config"
    config.write_text(
        f"Host cao-{box.name}\n  HostName {box.instance_id}\n  User another\n",
        encoding="utf-8",
    )
    update_ssh_config(box, tmp_path)
    before = config.read_bytes()
    (ssh / f"cao-{box.name}_ed25519").write_text("private", encoding="utf-8")
    runner = CheckRunner(box, tmp_path)
    original_run = runner.run
    temporary = []

    def fail_resolution(argv, timeout=15.0):
        if "-F" in argv:
            temporary.append(Path(argv[argv.index("-F") + 1]))
            return RunResult(1, stderr="invalid SSH config")
        return original_run(argv, timeout)

    runner.run = fail_resolution
    with pytest.raises(ConnectError, match="cannot resolve SSH config"):
        connect(box, runner, tmp_path, lambda _: True, lambda _: None, no_attach=True)
    assert temporary and all(not path.exists() for path in temporary)
    assert config.read_bytes() == before
    assert not (ssh / "cao_known_hosts").exists()


def test_different_hostname_does_not_block_connect(box, tmp_path):
    ssh = tmp_path / ".ssh"
    ssh.mkdir()
    config = ssh / "config"
    config.write_text("Host cao-box-1\n  HostName other-box\n  User custom\n", encoding="utf-8")
    update_ssh_config(box, tmp_path)
    (ssh / f"cao-{box.name}_ed25519").write_text("private", encoding="utf-8")
    runner = CheckRunner(box, tmp_path)
    original_run = runner.run

    def resolve_other(argv, timeout=15.0):
        result = original_run(argv, timeout)
        if tuple(argv[:4]) == ("ssh", "-o", "ForwardAgent=no", "-G"):
            if "-F" in argv:
                return RunResult(
                    0,
                    result.stdout.replace(f"hostname {box.instance_id}", "hostname other-box")
                    + "user custom\n",
                )
            return RunResult(0, result.stdout + f"user {box.user}\n")
        return result

    runner.run = resolve_other
    messages = []
    assert connect(box, runner, tmp_path, lambda _: True, messages.append, no_attach=True) == 0
    assert not any("FIX  ssh user" in message for message in messages)


def test_successful_probe_final_health_failure_keeps_ssh_setup(box, tmp_path, monkeypatch):
    from cli_agent_orchestrator.services.remote.checks import Check

    ssh = tmp_path / ".ssh"
    config = ssh / "config"

    def check_after_write(*_):
        if config.exists():
            return [Check("FIX", "cao-server /health", "check cao-server.service on the box")]
        return []

    monkeypatch.setattr(
        "cli_agent_orchestrator.services.remote.connect.check_box", check_after_write
    )
    messages = []
    assert (
        connect(box, FakeRunner(), tmp_path, lambda _: True, messages.append, no_attach=True) == 1
    )
    assert any("FIX  cao-server /health" in message for message in messages)
    assert config.exists() and "(managed by CAO" in config.read_text(encoding="utf-8")
    assert (ssh / "cao_known_hosts").exists()


def test_attach_interrupt_after_ssh_probe_keeps_setup(box, tmp_path, monkeypatch):
    monkeypatch.setattr("cli_agent_orchestrator.services.remote.connect.check_box", lambda *_: [])
    runner = FakeRunner()

    def interrupted(_):
        raise KeyboardInterrupt

    monkeypatch.setattr(runner, "run_interactive", interrupted)
    (tmp_path / ".ssh").mkdir()
    (tmp_path / ".ssh" / f"cao-{box.name}_ed25519").write_text("private", encoding="utf-8")
    with pytest.raises(KeyboardInterrupt):
        connect(box, runner, tmp_path, lambda _: True, lambda _: None)
    assert (tmp_path / ".ssh" / "config").exists()
    assert (tmp_path / ".ssh" / "cao_known_hosts").exists()


def test_changed_pin_after_write_is_not_rolled_back(box, tmp_path, monkeypatch):
    monkeypatch.setattr("cli_agent_orchestrator.services.remote.connect.check_box", lambda *_: [])
    ssh = tmp_path / ".ssh"
    ssh.mkdir()
    (ssh / f"cao-{box.name}_ed25519").write_text("private", encoding="utf-8")
    known = ssh / "cao_known_hosts"
    runner = FakeRunner()
    original_run = runner.run
    external = "other ssh-ed25519 b3RoZXI=\n"

    def edit_pin(argv, timeout=15.0):
        if argv[0] == "ssh" and "true" in argv:
            known.write_text(external, encoding="utf-8")
            return RunResult(255, stderr="Connection refused")
        return original_run(argv, timeout)

    runner.run = edit_pin
    messages = []
    assert connect(box, runner, tmp_path, lambda _: True, messages.append, no_attach=True) == 1
    assert known.read_text(encoding="utf-8") == external
    assert any("pin changed" in message for message in messages)


def test_non_utf8_config_cli_connects(box, tmp_path, monkeypatch):
    from cli_agent_orchestrator.services.remote import registry

    monkeypatch.setattr(registry, "CAO_HOME_DIR", tmp_path / "cao")
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    registry.save(box)
    runner = CheckRunner(box, tmp_path)
    monkeypatch.setattr("cli_agent_orchestrator.cli.commands.remote.Runner", lambda: runner)
    ssh = tmp_path / ".ssh"
    ssh.mkdir()
    config = ssh / "config"
    config.write_bytes(b"Host personal\n  HostName caf\xe9.test\n")
    (ssh / f"cao-{box.name}_ed25519").write_text("private", encoding="utf-8")
    result = CliRunner().invoke(cli, ["remote", "connect", box.name, "--yes", "--no-attach"])
    assert result.exit_code == 0, result.output
    assert b"caf\xe9.test" in config.read_bytes()


@pytest.mark.parametrize("damage", ["markers", "read_only_symlink"])
def test_unusable_config_stops_before_root_read(box, tmp_path, damage):
    ssh = tmp_path / ".ssh"
    ssh.mkdir()
    key = ssh / "cao-box-1_ed25519"
    key.write_text("private", encoding="utf-8")
    config = ssh / "config"
    if damage == "markers":
        config.write_text(
            "# >>> cao remote: cao-box-1 (managed by CAO; edits are replaced) >>>\n",
            encoding="utf-8",
        )
    else:
        target = tmp_path / "dotfiles" / "config"
        target.parent.mkdir()
        target.write_text("Host personal\n", encoding="utf-8")
        target.chmod(0o400)
        config.symlink_to(target)
    before = config.read_bytes()
    runner = CheckRunner(box, tmp_path)
    with pytest.raises((ConnectError, OSError, UnicodeError)):
        connect(box, runner, tmp_path, lambda _: True, lambda _: None, no_attach=True)
    assert not any("send-command" in command for command in runner.argv)
    assert config.read_bytes() == before
    assert not (ssh / "cao_known_hosts").exists()
    assert not (ssh / "config.cao-backup").exists()


def test_non_utf8_config_preserved_on_connect(box, tmp_path):
    ssh = tmp_path / ".ssh"
    ssh.mkdir()
    (ssh / "config").write_bytes(b"\xff")
    runner = CheckRunner(box, tmp_path)
    assert connect(box, runner, tmp_path, lambda _: True, lambda _: None, no_attach=True) == 0
    assert (ssh / "config").read_bytes().endswith(b"\xff")


@pytest.mark.parametrize("damage", ["markers", "read_only_symlink"])
def test_unusable_config_cli_exits_cleanly(box, tmp_path, monkeypatch, damage):
    from cli_agent_orchestrator.services.remote import registry

    monkeypatch.setattr(registry, "CAO_HOME_DIR", tmp_path / "cao")
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    registry.save(box)
    runner = CheckRunner(box, tmp_path)
    monkeypatch.setattr("cli_agent_orchestrator.cli.commands.remote.Runner", lambda: runner)
    ssh = tmp_path / ".ssh"
    ssh.mkdir()
    (ssh / "cao-box-1_ed25519").write_text("private", encoding="utf-8")
    config = ssh / "config"
    if damage == "markers":
        config.write_text(
            "# >>> cao remote: cao-box-1 (managed by CAO; edits are replaced) >>>\n",
            encoding="utf-8",
        )
    else:
        target = tmp_path / "dotfiles" / "config"
        target.parent.mkdir()
        target.write_text("Host personal\n", encoding="utf-8")
        target.chmod(0o400)
        config.symlink_to(target)
    before = config.read_bytes()
    result = CliRunner().invoke(cli, ["remote", "connect", box.name, "--yes", "--no-attach"])
    assert result.exit_code == 1
    assert result.exception is not None and not isinstance(
        result.exception, (OSError, UnicodeError)
    )
    assert "Traceback" not in result.output
    assert (
        len(
            [
                line
                for line in result.output.splitlines()
                if "SSH config" in line or "codec" in line or "writable" in line
            ]
        )
        == 1
    )
    assert config.read_bytes() == before
    assert not (ssh / "cao_known_hosts").exists()
    assert not (ssh / "config.cao-backup").exists()
    assert not any("send-command" in command for command in runner.argv)


def test_dangling_ssh_config_symlink_is_refused(box, tmp_path):
    ssh = tmp_path / ".ssh"
    ssh.mkdir()
    (ssh / "config").symlink_to(tmp_path / "missing-target")
    with pytest.raises(ConnectError, match="link has no target"):
        _check_ssh_config(box, tmp_path)


@pytest.mark.skipif(os.geteuid() == 0, reason="root bypasses file permission checks")
def test_unwritable_ssh_config_directory_is_refused(box, tmp_path):
    ssh = tmp_path / ".ssh"
    ssh.mkdir()
    ssh.chmod(0o500)
    try:
        with pytest.raises(ConnectError, match="directory is not writable"):
            _check_ssh_config(box, tmp_path)
    finally:
        ssh.chmod(0o700)


@pytest.mark.skipif(os.geteuid() == 0, reason="root bypasses file permission checks")
@pytest.mark.parametrize(
    ("target", "mode", "message"),
    [
        # Group-writable only: a write bit is set, but the owner cannot write.
        ("config", 0o464, "SSH config is not writable"),
        ("directory", 0o575, "SSH config directory is not writable"),
    ],
)
def test_config_preflight_checks_access_for_this_user(box, tmp_path, target, mode, message):
    ssh = tmp_path / ".ssh"
    ssh.mkdir()
    (ssh / "cao-box-1_ed25519").write_text("private", encoding="utf-8")
    config = ssh / "config"
    config.write_text("Host personal\n", encoding="utf-8")
    changed = config if target == "config" else ssh
    runner = CheckRunner(box, tmp_path)
    changed.chmod(mode)
    try:
        with pytest.raises(ConnectError, match=message):
            connect(box, runner, tmp_path, lambda _: True, lambda _: None, no_attach=True)
    finally:
        changed.chmod(0o700 if target == "directory" else 0o600)
    assert not any("send-command" in command for command in runner.argv)
    assert config.read_text(encoding="utf-8") == "Host personal\n"
    assert not (ssh / "cao_known_hosts").exists()


@pytest.mark.parametrize(
    "stderr", ["Host key verification failed", "WARNING: REMOTE HOST IDENTIFICATION HAS CHANGED!"]
)
def test_changed_pinned_key_suggests_rekey(box, tmp_path, stderr):
    ssh = tmp_path / ".ssh"
    ssh.mkdir()
    (ssh / "cao-box-1_ed25519").write_text("private", encoding="utf-8")
    known = ssh / "cao_known_hosts"
    known.write_text("cao-box-1 ssh-ed25519 b2xkLWtleQ==\n", encoding="utf-8")
    runner = CheckRunner(box, tmp_path)
    original_run = runner.run

    def changed(argv, timeout=15.0):
        if argv[0] == "ssh" and "true" in argv:
            runner.argv.append(tuple(argv))
            return RunResult(255, stderr=stderr)
        return original_run(argv, timeout)

    runner.run = changed
    messages = []
    assert connect(box, runner, tmp_path, lambda _: True, messages.append, no_attach=True) == 1
    assert any("--rekey" in message and "verify" in message.lower() for message in messages)
    assert not any("send-command" in command for command in runner.argv)
    assert known.read_text(encoding="utf-8") == "cao-box-1 ssh-ed25519 b2xkLWtleQ==\n"


def test_bad_pinned_host_fails_closed_without_root_command(box, tmp_path):
    ssh = tmp_path / ".ssh"
    ssh.mkdir()
    (ssh / "cao_known_hosts").write_text("cao-box-1 ssh-ed25519 !!!\n", encoding="utf-8")
    runner = CheckRunner(box, tmp_path)
    with pytest.raises(ConnectError, match="invalid.*host key") as error:
        connect(box, runner, tmp_path, lambda _: True, lambda _: None, no_attach=True)
    assert str(ssh / "cao_known_hosts") in str(error.value)
    assert "--rekey" in str(error.value)
    assert not any("send-command" in command for command in runner.argv)
    assert not (ssh / "config").exists()


SAFE_PIN = "ssh-ed25519 c2FmZS1rZXk="


class _OrderedRunner(FakeRunner):
    """Record each SSM read in a shared event list next to tells and asks."""

    def __init__(self, events: list[str]) -> None:
        super().__init__()
        self.events = events

    def run(self, argv: Sequence[str], timeout: float = 15.0) -> RunResult:
        if "send-command" in argv:
            self.events.append("ssm")
        return super().run(argv, timeout)


def _rekey_events(box, tmp_path, answer, events, tell=True):
    def ask(action):
        events.append(f"ask:{action}")
        return answer

    return ensure_host_key(
        box,
        _OrderedRunner(events),
        tmp_path,
        rekey=True,
        ask=ask,
        tell=(lambda message: events.append(f"tell:{message}")) if tell else None,
    )


def _expected_events(old_lines, action):
    new = f"New host key fingerprint for cao-box-1: {_fingerprint(SAFE_PIN)}"
    return ["ssm", *[f"tell:{line}" for line in old_lines], f"tell:{new}", f"ask:{action}"]


@pytest.mark.parametrize("answer", [True, False])
def test_bad_pinned_host_rekey_shows_box_fingerprint_before_asking(box, tmp_path, answer):
    ssh = tmp_path / ".ssh"
    ssh.mkdir()
    pin = ssh / "cao_known_hosts"
    original = "github.com ssh-ed25519 Z2g=\ncao-box-1 ssh-ed25519 !!!\n"
    pin.write_text(original, encoding="utf-8")
    events: list[str] = []
    if answer:
        assert _rekey_events(box, tmp_path, answer, events)
        assert pin.read_text(encoding="utf-8") == (
            f"github.com ssh-ed25519 Z2g=\ncao-box-1 {SAFE_PIN}\n"
        )
    else:
        with pytest.raises(ConnectError, match="declined"):
            _rekey_events(box, tmp_path, answer, events)
        assert pin.read_text(encoding="utf-8") == original
    assert events == _expected_events(
        ["The pinned host key for cao-box-1 can't be read, so it has no old fingerprint"],
        f"Replace invalid pinned host key in {pin} for cao-box-1",
    )


@pytest.mark.parametrize("answer", [True, False])
def test_duplicate_pins_rekey_shows_fingerprints_before_asking(box, tmp_path, answer):
    ssh = tmp_path / ".ssh"
    ssh.mkdir()
    pin = ssh / "cao_known_hosts"
    original = (
        "cao-box-1 ssh-ed25519 b2xkLWtleQ== old\n"
        "cao-box-1\tssh-ed25519 b3RoZXIta2V5\n"
        "cao-box-1 ssh-ed25519 !!!\n"
    )
    pin.write_text(original, encoding="utf-8")
    events: list[str] = []
    if answer:
        assert _rekey_events(box, tmp_path, answer, events)
        assert pin.read_text(encoding="utf-8") == f"cao-box-1 {SAFE_PIN}\n"
    else:
        with pytest.raises(ConnectError, match="declined"):
            _rekey_events(box, tmp_path, answer, events)
        assert pin.read_text(encoding="utf-8") == original
    assert events == _expected_events(
        [
            f"Old host key fingerprint for cao-box-1: {_fingerprint('ssh-ed25519 b2xkLWtleQ==')}",
            f"Old host key fingerprint for cao-box-1: {_fingerprint('ssh-ed25519 b3RoZXIta2V5')}",
        ],
        f"Replace multiple pinned host keys in {pin} for cao-box-1",
    )


@pytest.mark.parametrize(
    "original",
    [
        "cao-box-1 ssh-ed25519 !!!\n",
        "cao-box-1 ssh-ed25519 b2xkLWtleQ==\ncao-box-1 ssh-ed25519 c2FmZS1rZXk=\n",
    ],
    ids=["invalid", "duplicate"],
)
def test_bad_or_duplicate_pin_rekey_without_tell_is_declined(box, tmp_path, original):
    ssh = tmp_path / ".ssh"
    ssh.mkdir()
    pin = ssh / "cao_known_hosts"
    pin.write_text(original, encoding="utf-8")
    events: list[str] = []
    with pytest.raises(ConnectError, match="declined"):
        _rekey_events(box, tmp_path, True, events, tell=False)
    assert not any(event.startswith("ask:") for event in events)
    assert pin.read_text(encoding="utf-8") == original


@pytest.mark.parametrize(
    "original",
    [
        "cao-box-1 ssh-ed25519 !!!\n",
        "cao-box-1 ssh-ed25519 b2xkLWtleQ==\ncao-box-1 ssh-ed25519 c2FmZS1rZXk=\n",
    ],
    ids=["invalid", "duplicate"],
)
def test_yes_does_not_approve_duplicate_or_invalid_pin_replacement(box, tmp_path, original):
    ssh = tmp_path / ".ssh"
    ssh.mkdir()
    pin = ssh / "cao_known_hosts"
    pin.write_text(original, encoding="utf-8")
    confirmed = []

    def decline(action):
        confirmed.append(action)
        return False

    with pytest.raises(ConnectError, match="declined"):
        ensure_host_key(
            box,
            FakeRunner(),
            tmp_path,
            rekey=True,
            ask=lambda _: True,
            tell=lambda _: None,
            confirm=decline,
        )
    assert len(confirmed) == 1 and "Replace" in confirmed[0]
    assert pin.read_text(encoding="utf-8") == original


def test_bad_pinned_host_rekey_can_replace_after_consent(box, tmp_path):
    ssh = tmp_path / ".ssh"
    ssh.mkdir()
    pin = ssh / "cao_known_hosts"
    pin.write_text("cao-box-1 ssh-ed25519 !!!\n", encoding="utf-8")
    runner = FakeRunner()
    messages = []
    assert ensure_host_key(
        box, runner, tmp_path, rekey=True, ask=lambda _: True, tell=messages.append
    )
    assert "!!!" not in pin.read_text(encoding="utf-8")
    assert not any("Old host key fingerprint" in message for message in messages)


def test_bad_pinned_host_rekey_removes_tab_separated_pin(box, tmp_path):
    ssh = tmp_path / ".ssh"
    ssh.mkdir()
    pin = ssh / "cao_known_hosts"
    pin.write_text("cao-box-1\tssh-ed25519 !!!\n", encoding="utf-8")
    assert ensure_host_key(
        box, FakeRunner(), tmp_path, rekey=True, ask=lambda _: True, tell=lambda _: None
    )
    assert pin.read_text(encoding="utf-8") == "cao-box-1 ssh-ed25519 c2FmZS1rZXk=\n"


def test_duplicate_pins_fail_closed_without_root_command(box, tmp_path):
    ssh = tmp_path / ".ssh"
    ssh.mkdir()
    (ssh / "cao_known_hosts").write_text(
        "cao-box-1 ssh-ed25519 c2FmZS1rZXk=\ncao-box-1\tssh-ed25519 c2FmZS1rZXk=\n",
        encoding="utf-8",
    )
    runner = CheckRunner(box, tmp_path)
    with pytest.raises(ConnectError, match="multiple pinned host keys") as error:
        connect(box, runner, tmp_path, lambda _: True, lambda _: None, no_attach=True)
    message = str(error.value)
    assert str(ssh / "cao_known_hosts") in message
    assert "--rekey" in message and "delete" in message
    assert not any("send-command" in command for command in runner.argv)
    assert not (ssh / "config").exists()


def test_duplicate_pins_rekey_replaces_all_with_one(box, tmp_path):
    ssh = tmp_path / ".ssh"
    ssh.mkdir()
    pin = ssh / "cao_known_hosts"
    pin.write_text(
        "cao-box-1 ssh-ed25519 c2FmZS1rZXk=\ncao-box-1\tssh-ed25519 b2xkLWtleQ==\n",
        encoding="utf-8",
    )
    actions = []

    def approve(action):
        actions.append(action)
        return True

    assert ensure_host_key(
        box, FakeRunner(), tmp_path, rekey=True, ask=approve, tell=lambda _: None
    )
    assert pin.read_text(encoding="utf-8") == "cao-box-1 ssh-ed25519 c2FmZS1rZXk=\n"
    assert any("Replace multiple pinned host keys" in action for action in actions)


@pytest.mark.parametrize(
    ("name", "entry"),
    [("box-1", "{broken"), ("box-1", '{"name":"box-1","profile":"bad!"}'), ("old-dash", "{broken")],
)
def test_remove_corrupt_registration_by_name(tmp_path, monkeypatch, name, entry):
    from cli_agent_orchestrator.services.remote import registry

    monkeypatch.setattr(registry, "CAO_HOME_DIR", tmp_path / "cao")
    monkeypatch.setattr("cli_agent_orchestrator.cli.commands.remote.Path.home", lambda: tmp_path)
    path = registry.registry_dir() / f"{name}.json"
    path.parent.mkdir(parents=True)
    path.write_text(entry, encoding="utf-8")
    result = CliRunner().invoke(cli, ["remote", "remove", name, "--yes"])
    assert result.exit_code == 0
    assert not path.exists()


def test_remove_corrupt_registration_warns_about_managed_ssh_artifacts(box, tmp_path, monkeypatch):
    from cli_agent_orchestrator.services.remote import registry

    monkeypatch.setattr(registry, "CAO_HOME_DIR", tmp_path / "cao")
    monkeypatch.setattr("cli_agent_orchestrator.cli.commands.remote.Path.home", lambda: tmp_path)
    path = registry.registry_dir() / f"{box.name}.json"
    path.parent.mkdir(parents=True)
    path.write_text("{broken", encoding="utf-8")
    update_ssh_config(box, tmp_path)
    config = tmp_path / ".ssh" / "config"
    result = CliRunner().invoke(cli, ["remote", "remove", box.name, "--yes"])
    assert result.exit_code == 0
    assert not path.exists()
    assert "Host cao-box-1" in config.read_text(encoding="utf-8")
    assert "cao-box-1" in result.output
    assert "config" in result.output and "cao_known_hosts" in result.output
    assert "Warning:" in result.output


@pytest.mark.parametrize("exception", [OSError("unreadable config"), UnicodeError("bad encoding")])
def test_remove_cleanup_file_errors_are_one_line(box, tmp_path, monkeypatch, exception):
    from cli_agent_orchestrator.services.remote import registry

    monkeypatch.setattr(registry, "CAO_HOME_DIR", tmp_path / "cao")
    monkeypatch.setattr("cli_agent_orchestrator.cli.commands.remote.Path.home", lambda: tmp_path)
    registry.save(box)

    def fail(*args):
        raise exception

    monkeypatch.setattr("cli_agent_orchestrator.cli.commands.remote.has_ssh_artifacts", fail)
    result = CliRunner().invoke(cli, ["remote", "remove", box.name, "--yes"])
    assert result.exit_code == (0 if isinstance(exception, OSError) else 1)
    assert "Traceback" not in result.output
    if isinstance(exception, OSError):
        assert "could not be checked" in result.output
        assert not registry.path_for(box.name).exists()
    else:
        assert str(exception) in result.output
        assert registry.load(box.name) == box


@pytest.mark.parametrize("edit", ["blank", "missing_dash", "moved_main"])
def test_hand_edits_survive_three_updates(box, tmp_path, edit):
    config = tmp_path / ".ssh" / "config"
    config.parent.mkdir()
    original = "Host *\n  ForwardAgent yes\nHost personal\n  User me\n"
    config.write_text(original, encoding="utf-8")
    update_ssh_config(box, tmp_path)
    content = config.read_text(encoding="utf-8")
    main_start = content.index("# >>> cao remote: cao-box-1 ")
    dash_start = content.index("# >>> cao remote: cao-box-1-dash ")
    dash_end = content.index("\n", content.index("# <<< cao remote: cao-box-1-dash ")) + 1
    main_end = content.index("\n", content.index("# <<< cao remote: cao-box-1 ")) + 1
    if edit == "blank":
        content = content[:main_end] + "\n" + content[main_end:]
    elif edit == "missing_dash":
        content = content[:dash_start] + content[dash_end:]
    else:
        main = content[main_start:main_end]
        content = main + content[:main_start] + content[main_end:]
    content += "Host work\n  User colleague\n"
    config.write_text(content, encoding="utf-8")
    for _ in range(2):
        before = config.read_text(encoding="utf-8")
        update_ssh_config(box, tmp_path)
        after = config.read_text(encoding="utf-8")
        assert "Host work\n  User colleague\n" in after
        assert "Host *\n  ForwardAgent yes\nHost personal\n  User me\n" in after
        if after != before:
            assert (config.parent / "config.cao-backup").read_text(encoding="utf-8") == before


@pytest.mark.parametrize("damage", ["missing_end", "duplicate", "out_of_order", "nested"])
def test_corrupt_markers_fail_closed(box, tmp_path, damage):
    config = tmp_path / ".ssh" / "config"
    config.parent.mkdir()
    update_ssh_config(box, tmp_path)
    text = config.read_text(encoding="utf-8")
    start = next(line for line in text.splitlines() if line.startswith("# >>> cao remote:"))
    end = next(line for line in text.splitlines() if line.startswith("# <<< cao remote:"))
    if damage == "missing_end":
        text = text.replace(end + "\n", "")
    elif damage == "duplicate":
        text += start + "\nHost duplicate\n" + end + "\n"
    elif damage == "out_of_order":
        text = end + "\n" + text.replace(end + "\n", "", 1)
    else:
        text = text.replace(start + "\n", start + "\n" + start + "\n", 1)
    config.write_text(text, encoding="utf-8")
    backup_path = config.parent / "config.cao-backup"
    backup = backup_path.read_bytes() if backup_path.exists() else None
    with pytest.raises(ConnectError):
        update_ssh_config(box, tmp_path)
    assert config.read_text(encoding="utf-8") == text
    assert (backup_path.read_bytes() if backup_path.exists() else None) == backup
    with pytest.raises(ConnectError):
        remove_ssh_artifacts(box, tmp_path)
    assert config.read_text(encoding="utf-8") == text


def test_written_blocks_precede_user_hosts_and_share_dashboard_settings(box, tmp_path):
    config = tmp_path / ".ssh" / "config"
    config.parent.mkdir()
    config.write_text("Host *\n  ForwardAgent yes\n", encoding="utf-8")
    update_ssh_config(box, tmp_path)
    text = config.read_text(encoding="utf-8")
    assert text.index("Host cao-box-1") < text.index("Host *")
    assert "Host cao-box-1 cao-box-1-dash" in text
    assert "StrictHostKeyChecking yes" in text
    assert "ForwardAgent no" in text
    if shutil.which("ssh"):
        for host in ("cao-box-1", "cao-box-1-dash"):
            output = subprocess.run(
                ["ssh", "-G", "-F", str(config), host], capture_output=True, text=True, check=True
            ).stdout.lower()
            assert "stricthostkeychecking true" in output or "stricthostkeychecking yes" in output
            assert "forwardagent no" in output
            assert "hostkeyalias cao-box-1" in output
            assert "proxycommand sh -c" in output
            assert "--profile work" in output
            assert "--region us-east-1" in output
            assert "userknownhostsfile " in output and "/cao_known_hosts" in output
            if host.endswith("-dash"):
                assert "gatewayports no" in output
                assert "localforward [127.0.0.1]:19889 [127.0.0.1]:9889" in output


def test_invalid_profile_and_dash_suffix_rejected(box):
    from cli_agent_orchestrator.services.remote.registry import RemoteConfigError

    for name, profile in (("box-1", "x$(touch${IFS}file)"), ("dev-dash", "work")):
        with pytest.raises(RemoteConfigError):
            RemoteBox(name, box.instance_id, box.region, profile)


def test_existing_invalid_registration_is_rejected(box, tmp_path, monkeypatch):
    from cli_agent_orchestrator.services.remote import registry

    monkeypatch.setattr(registry, "CAO_HOME_DIR", tmp_path)
    for name, profile in (("box-1", "x$(touch${IFS}file)"), ("dev-dash", "work")):
        entry = tmp_path / "remote" / f"{name}.json"
        entry.parent.mkdir(exist_ok=True)
        entry.write_text(
            json.dumps(
                dict(
                    name=name,
                    instance_id=box.instance_id,
                    region=box.region,
                    profile=profile,
                    mode="herdr",
                )
            ),
            encoding="utf-8",
        )
        with pytest.raises(registry.RemoteConfigError):
            registry.load(name)


@pytest.mark.parametrize(
    "value",
    [
        "garbage",
        "ssh-rsa c2FmZS1rZXk=",
        "ssh-ed25519 c2FmZS1rZXk=\nssh-ed25519 c2FmZS1rZXk=",
        "ssh-ed25519 !!!",
    ],
)
def test_host_key_validation_rejects_invalid_values(value):
    with pytest.raises(ConnectError, match="invalid ed25519 host key"):
        parse_host_key(value)


def test_host_key_accepts_comment_but_pins_only_key(box, tmp_path):
    assert parse_host_key("ssh-ed25519 c2FmZS1rZXk= root@host") == "ssh-ed25519 c2FmZS1rZXk="
    assert parse_host_key("ssh-ed25519 c2FmZS1rZXk=") == "ssh-ed25519 c2FmZS1rZXk="


def test_run_command_parameters_are_json(box, tmp_path):
    runner = FakeRunner()
    ssh = tmp_path / ".ssh"
    ssh.mkdir()
    (ssh / "cao-box-1_ed25519.pub").write_text(
        "ssh-ed25519 cHVibGljLWtleQ== workstation", encoding="utf-8"
    )
    install_public_key(box, runner, tmp_path)
    command = next(argv for argv in runner.argv if "send-command" in argv)
    parameters = json.loads(command[command.index("--parameters") + 1])
    assert len(parameters["commands"]) == 1
    assert "runuser -u" in parameters["commands"][0]


def test_unreachable_probe_exits_one_without_ready(box, tmp_path, monkeypatch):
    monkeypatch.setattr("cli_agent_orchestrator.services.remote.connect.check_box", lambda *_: [])
    runner = FakeRunner()
    original = runner.run

    def unreachable(argv, timeout=15.0):
        if argv[0] == "ssh" and "true" in argv:
            return RunResult(255, stderr="Connection refused")
        return original(argv, timeout)

    monkeypatch.setattr(runner, "run", unreachable)
    messages = []
    assert connect(box, runner, tmp_path, lambda _: True, messages.append, no_attach=True) == 1
    assert any(line.startswith("FIX  ssh:") for line in messages)
    assert "Ready:" not in messages


@pytest.mark.parametrize("failed_command", ["aws", "ssh-keygen"])
def test_failed_interactive_setup_exits_one(box, tmp_path, monkeypatch, failed_command):
    from cli_agent_orchestrator.services.remote.checks import Check

    checks = [Check("FIX", "aws-login", "login")] if failed_command == "aws" else []
    monkeypatch.setattr(
        "cli_agent_orchestrator.services.remote.connect.check_box", lambda *_: checks
    )
    runner = FakeRunner()

    def failed(argv):
        runner.interactive.append(tuple(argv))
        return RunResult(7)

    monkeypatch.setattr(runner, "run_interactive", failed)
    assert connect(box, runner, tmp_path, lambda _: True, lambda _: None) == 1
    assert len(runner.interactive) == 1


def test_declined_prompt_exits_one(box, tmp_path, monkeypatch):
    monkeypatch.setattr("cli_agent_orchestrator.services.remote.connect.check_box", lambda *_: [])
    assert connect(box, FakeRunner(), tmp_path, lambda _: False, lambda _: None) == 1


def test_attach_exit_code_is_forwarded(box, tmp_path, monkeypatch):
    monkeypatch.setattr("cli_agent_orchestrator.services.remote.connect.check_box", lambda *_: [])
    runner = FakeRunner()
    original = runner.run_interactive

    def attach_failure(argv):
        if argv[0] == "herdr":
            return RunResult(17)
        return original(argv)

    monkeypatch.setattr(runner, "run_interactive", attach_failure)
    assert connect(box, runner, tmp_path, lambda _: True, lambda _: None) == 17


def test_rekey_shows_fingerprints_and_asks_again(box, tmp_path, monkeypatch):
    monkeypatch.setattr("cli_agent_orchestrator.services.remote.connect.check_box", lambda *_: [])
    known = tmp_path / ".ssh" / "cao_known_hosts"
    known.parent.mkdir()
    known.write_text("cao-box-1 ssh-ed25519 b2xkLWtleQ==\n", encoding="utf-8")
    actions = []
    messages = []

    def ask(action):
        actions.append(action)
        return "Replace changed" not in action

    assert connect(box, FakeRunner(), tmp_path, ask, messages.append, rekey=True) == 1
    assert len([action for action in actions if "host key" in action.lower()]) >= 2
    assert any("SHA256:" in message for message in messages)
    assert known.read_text(encoding="utf-8") == "cao-box-1 ssh-ed25519 b2xkLWtleQ==\n"


def test_host_key_changed_stops_then_rekeys(box, tmp_path):
    ssh = tmp_path / ".ssh"
    ssh.mkdir()
    known = ssh / "cao_known_hosts"
    known.write_text("cao-box-1 ssh-ed25519 b2xkLWtleQ==\n", encoding="utf-8")
    runner = FakeRunner()
    assert not ensure_host_key(box, runner, tmp_path)
    assert not any("send-command" in command for command in runner.argv)
    assert ensure_host_key(
        box, runner, tmp_path, rekey=True, ask=lambda _: True, tell=lambda _: None
    )
    assert "c2FmZS1rZXk=" in known.read_text(encoding="utf-8")


def test_rekey_helper_cannot_replace_without_consent(box, tmp_path):
    ssh = tmp_path / ".ssh"
    ssh.mkdir()
    known = ssh / "cao_known_hosts"
    original = "cao-box-1 ssh-ed25519 b2xkLWtleQ==\n"
    known.write_text(original, encoding="utf-8")
    with pytest.raises(ConnectError, match="declined"):
        ensure_host_key(box, FakeRunner(), tmp_path, rekey=True)
    assert known.read_text(encoding="utf-8") == original


def _rekey_cli_setup(box, tmp_path, monkeypatch):
    from cli_agent_orchestrator.services.remote import registry

    monkeypatch.setattr(registry, "CAO_HOME_DIR", tmp_path / "cao")
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setattr("cli_agent_orchestrator.services.remote.connect.check_box", lambda *_: [])
    registry.save(box)
    runner = FakeRunner()
    monkeypatch.setattr("cli_agent_orchestrator.cli.commands.remote.Runner", lambda: runner)
    ssh = tmp_path / ".ssh"
    ssh.mkdir()
    (ssh / "cao-box-1_ed25519").write_text("private", encoding="utf-8")
    update_ssh_config(box, tmp_path)
    known = ssh / "cao_known_hosts"
    known.write_text("cao-box-1 ssh-ed25519 b2xkLWtleQ==\n", encoding="utf-8")
    return runner, known


def test_yes_does_not_approve_changed_host_key_without_terminal(box, tmp_path, monkeypatch):
    runner, known = _rekey_cli_setup(box, tmp_path, monkeypatch)
    monkeypatch.setattr(
        "cli_agent_orchestrator.cli.commands.remote._stdin_is_terminal",
        lambda: False,
        raising=False,
    )
    result = CliRunner().invoke(
        cli, ["remote", "connect", box.name, "--yes", "--rekey", "--no-attach"]
    )
    assert result.exit_code == 1
    assert "Traceback" not in result.output
    assert "terminal" in result.output and "--yes" in result.output
    assert "cao_known_hosts" in result.output
    assert "Old host key fingerprint" in result.output
    assert known.read_text(encoding="utf-8") == "cao-box-1 ssh-ed25519 b2xkLWtleQ==\n"
    assert not runner.interactive


@pytest.mark.parametrize(("answer", "exit_code"), [("n\n", 1), ("y\n", 0)])
def test_yes_still_asks_before_replacing_changed_host_key(
    box, tmp_path, monkeypatch, answer, exit_code
):
    _, known = _rekey_cli_setup(box, tmp_path, monkeypatch)
    monkeypatch.setattr(
        "cli_agent_orchestrator.cli.commands.remote._stdin_is_terminal",
        lambda: True,
        raising=False,
    )
    result = CliRunner().invoke(
        cli, ["remote", "connect", box.name, "--yes", "--rekey", "--no-attach"], input=answer
    )
    assert result.exit_code == exit_code, result.output
    assert "Replace changed host key for cao-box-1? [y/N]" in result.output
    pinned = known.read_text(encoding="utf-8")
    if exit_code:
        assert pinned == "cao-box-1 ssh-ed25519 b2xkLWtleQ==\n"
    else:
        assert pinned == "cao-box-1 ssh-ed25519 c2FmZS1rZXk=\n"


def test_rekey_replacement_uses_confirm_not_ask(box, tmp_path):
    ssh = tmp_path / ".ssh"
    ssh.mkdir()
    known = ssh / "cao_known_hosts"
    original = "cao-box-1 ssh-ed25519 b2xkLWtleQ==\n"
    known.write_text(original, encoding="utf-8")
    with pytest.raises(ConnectError, match="declined"):
        ensure_host_key(
            box,
            FakeRunner(),
            tmp_path,
            rekey=True,
            ask=lambda _: True,
            tell=lambda _: None,
            confirm=lambda _: False,
        )
    assert known.read_text(encoding="utf-8") == original


def test_connect_no_consent_leaves_files_unchanged(box, tmp_path, monkeypatch):
    monkeypatch.setattr("cli_agent_orchestrator.services.remote.connect.check_box", lambda *_: [])
    runner = FakeRunner()
    messages: list[str] = []
    connect(box, runner, tmp_path, lambda _: False, messages.append, no_attach=True)
    assert not (tmp_path / ".ssh").exists()
    assert not runner.interactive


@pytest.mark.parametrize("declined", ["login", "key", "config", "pin", "install"])
def test_each_declined_action_preserves_its_artifacts(box, tmp_path, monkeypatch, declined):
    from cli_agent_orchestrator.services.remote.checks import Check

    checks = [Check("FIX", "aws-login", "login")] if declined == "login" else []
    monkeypatch.setattr(
        "cli_agent_orchestrator.services.remote.connect.check_box", lambda *_: checks
    )
    ssh = tmp_path / ".ssh"
    if declined in {"config", "pin", "install"}:
        ssh.mkdir()
        (ssh / "cao-box-1_ed25519").write_text("private", encoding="utf-8")
        (ssh / "cao-box-1_ed25519.pub").write_text(
            "ssh-ed25519 cHVibGljLWtleQ== workstation", encoding="utf-8"
        )
    runner = FakeRunner()
    if declined == "install":
        original_run = runner.run

        def denied(argv, timeout=15.0):
            if argv[0] == "ssh" and "true" in argv:
                return RunResult(255, stderr="Permission denied (publickey).")
            return original_run(argv, timeout)

        monkeypatch.setattr(runner, "run", denied)
    prefixes = {
        "login": "Run aws sso login",
        "key": "Create SSH key",
        "config": "Update managed SSH entries",
        "pin": "Read the host key",
        "install": "Install SSH public key",
    }
    assert (
        connect(
            box,
            runner,
            tmp_path,
            lambda action: not action.startswith(prefixes[declined]),
            lambda _: None,
            no_attach=True,
        )
        == 1
    )
    if declined in {"login", "key", "config"}:
        assert not (ssh / "config").exists()
    if declined == "pin":
        assert not (ssh / "cao_known_hosts").exists()
    assert not any("authorized_keys" in " ".join(argv) for argv in runner.argv)


def test_connect_no_attach_writes_and_reports_ready(box, tmp_path, monkeypatch):
    monkeypatch.setattr("cli_agent_orchestrator.services.remote.connect.check_box", lambda *_: [])
    runner = FakeRunner()
    messages: list[str] = []
    connect(box, runner, tmp_path, lambda _: True, messages.append, no_attach=True)
    assert (tmp_path / ".ssh" / "config").exists()
    assert any(line == "Ready:" for line in messages)
    assert any(line.startswith("Attach: herdr --remote cao-box-1") for line in messages)
    assert runner.interactive[0][0] == "ssh-keygen"
    assert all(argv[0] != "herdr" for argv in runner.interactive)


def test_attach_argv_per_mode(box):
    assert attach_argv(box) == [
        "herdr",
        "--remote",
        "cao-box-1",
        "--session",
        "cao-i-0123456789abcdef",
    ]
    tmux = RemoteBox(box.name, box.instance_id, box.region, box.aws_profile, mode="tmux")
    assert attach_argv(tmux) == [
        "ssh",
        "-o",
        "ForwardAgent=no",
        "-t",
        "cao-box-1",
        "tmux",
        "attach",
    ]


def test_probe_disables_agent_forwarding(box, tmp_path, monkeypatch):
    monkeypatch.setattr("cli_agent_orchestrator.services.remote.connect.check_box", lambda *_: [])
    runner = FakeRunner()
    assert connect(box, runner, tmp_path, lambda _: True, lambda _: None, no_attach=True) == 0
    probe = next(argv for argv in runner.argv if argv[0] == "ssh" and "true" in argv)
    assert probe[probe.index("-o") + 1] == "ForwardAgent=no"


def test_allowlist_uses_no_private_key_read_or_raw_public_key(box, tmp_path, monkeypatch):
    monkeypatch.setattr("cli_agent_orchestrator.services.remote.connect.check_box", lambda *_: [])
    ssh = tmp_path / ".ssh"
    ssh.mkdir()
    public = "ssh-ed25519 cHVibGljLWtleQ== comment"
    (ssh / "cao-box-1_ed25519.pub").write_text(public, encoding="utf-8")
    runner = FakeRunner()
    connect(box, runner, tmp_path, lambda _: True, lambda _: None, no_attach=True)
    rendered = "\n".join(" ".join(argv) for argv in [*runner.argv, *runner.interactive])
    assert public not in rendered
    keygen = next(argv for argv in runner.interactive if argv[0] == "ssh-keygen")
    assert keygen[keygen.index("-f") + 1].endswith("cao-box-1_ed25519")
    assert "send-command" in rendered
    assert "cat /etc/ssh/ssh_host_ed25519_key.pub" in rendered


def test_canary_is_not_rendered(box, tmp_path, monkeypatch):
    aws = tmp_path / ".aws"
    aws.mkdir()
    canary = "CANARY-NOT-IN-CONNECT-OUTPUT"
    (aws / "credentials").write_text(f"[work]\naws_access_key_id={canary}\n", encoding="utf-8")
    runner = CheckRunner(box, tmp_path)
    original_run = runner.run

    def canary_run(argv, timeout=15.0):
        if tuple(argv) == ("aws", "sts", "get-caller-identity", "--profile", "work"):
            runner.argv.append(tuple(argv))
            return RunResult(1, stderr=f"credential error: {canary}")
        return original_run(argv, timeout)

    monkeypatch.setattr(runner, "run", canary_run)
    messages: list[str] = []
    connect(box, runner, tmp_path, lambda _: False, messages.append, no_attach=True)
    assert any(command[:3] == ("aws", "sts", "get-caller-identity") for command in runner.argv)
    assert canary not in "\n".join(messages)


@pytest.mark.parametrize("recheck_succeeds", [True, False])
def test_successful_key_install_runs_post_install_recheck(
    box, tmp_path, monkeypatch, recheck_succeeds
):
    ssh = tmp_path / ".ssh"
    ssh.mkdir()
    (ssh / "cao-box-1_ed25519").write_text("private", encoding="utf-8")
    (ssh / "cao-box-1_ed25519.pub").write_text(
        "ssh-ed25519 cHVibGljLWtleQ== workstation\n", encoding="utf-8"
    )
    runner = CheckRunner(box, tmp_path)
    original_run = runner.run
    installed = False

    def run(argv, timeout=15.0):
        nonlocal installed
        command = tuple(argv)
        if "send-command" in command and "authorized_keys" in " ".join(command):
            installed = True
        if command[0] == "ssh" and "true" in command:
            runner.argv.append(command)
            return RunResult(
                0 if installed and recheck_succeeds else 255,
                stderr="Permission denied (publickey).",
            )
        return original_run(argv, timeout)

    monkeypatch.setattr(runner, "run", run)
    messages = []
    assert connect(box, runner, tmp_path, lambda _: True, messages.append, no_attach=True) == (
        0 if recheck_succeeds else 1
    )
    assert installed
    assert sum(command[0] == "ssh" and "true" in command for command in runner.argv) == (
        3 if recheck_succeeds else 2
    )
    assert sum(command[0] == "ssh" and "-V" in command for command in runner.argv) == (
        2 if recheck_succeeds else 1
    )
    assert any(
        message.startswith(
            ("OK   ssh-connect: connected", "FIX  ssh-connect: SSH connection failed")
        )
        for message in messages
    )


def test_ssm_send_error_reports_cause(box):
    runner = FakeRunner()
    runner.run = lambda argv, timeout=15.0: RunResult(1, stderr="AccessDenied: ssm:SendCommand")
    with pytest.raises(ConnectError, match="AccessDenied: ssm:SendCommand"):
        _run_command(runner, box, "true")


@pytest.mark.parametrize(
    "error", ["AccessDenied: ssm:GetCommandInvocation", "AccessDenied: InvocationDoesNotExist"]
)
def test_ssm_poll_access_error_does_not_timeout(box, error):
    runner = FakeRunner()
    original_run = runner.run

    def run(argv, timeout=15.0):
        if "get-command-invocation" in argv:
            return RunResult(1, stderr=error)
        return original_run(argv, timeout)

    runner.run = run
    with pytest.raises(ConnectError, match=error):
        _run_command(runner, box, "true", timeout=0.1)


def test_ssm_poll_retries_only_invocation_not_yet_visible(box):
    runner = FakeRunner()
    original_run = runner.run
    poll_count = 0

    def run(argv, timeout=15.0):
        nonlocal poll_count
        if "get-command-invocation" in argv:
            poll_count += 1
            if poll_count == 1:
                return RunResult(1, stderr="InvocationDoesNotExist: command not yet visible")
        return original_run(argv, timeout)

    runner.run = run
    assert _run_command(runner, box, "true") == "ssh-ed25519 c2FmZS1rZXk=\n"
    assert poll_count == 2


def test_key_install_preserves_unterminated_authorized_key(box, tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    ssh = tmp_path / ".ssh"
    ssh.mkdir()
    (ssh / "cao-box-1_ed25519.pub").write_text(
        "ssh-ed25519 cHVibGljLWtleQ== workstation\n", encoding="utf-8"
    )
    authorized = ssh / "authorized_keys"
    authorized.write_text("ssh-ed25519 b2xk old", encoding="utf-8")

    class LocalRunner(FakeRunner):
        def run(self, argv, timeout=15.0):
            if "send-command" in argv:
                command = json.loads(argv[argv.index("--parameters") + 1])["commands"][0]
                script = shlex.split(command)[-1]
                result = subprocess.run(["sh", "-c", script], capture_output=True, text=True)
                assert result.returncode == 0, result.stderr
            return super().run(argv, timeout)

    runner = LocalRunner()
    install_public_key(box, runner, tmp_path)
    install_public_key(box, runner, tmp_path)
    assert authorized.read_text(encoding="utf-8") == (
        "ssh-ed25519 b2xk old\nssh-ed25519 cHVibGljLWtleQ== workstation\n"
    )


@pytest.mark.parametrize("value", ["not-a-key", "ssh-rsa c2FmZQ==", "ssh-ed25519 !!!", "a\nb"])
def test_public_key_validation_rejects_non_public_input(value):
    with pytest.raises(ConnectError, match="public key"):
        parse_public_key(value)


def test_public_key_run_command_uses_base64_and_is_idempotent(box, tmp_path):
    ssh = tmp_path / ".ssh"
    ssh.mkdir()
    public = "ssh-ed25519 cHVibGljLWtleQ== workstation"
    (ssh / "cao-box-1_ed25519.pub").write_text(public, encoding="utf-8")
    runner = FakeRunner()
    install_public_key(box, runner, tmp_path)
    install_public_key(box, runner, tmp_path)
    commands = [" ".join(argv) for argv in runner.argv if "send-command" in argv]
    assert len(commands) == 2
    assert public not in "\n".join(commands)
    assert "c3NoLWVkMjU1MTkgY0hWaWJHbGpMV3RsZVE9PSB3b3Jrc3RhdGlvbg==" in commands[0]
    assert "runuser -u" in commands[0]
    assert "authorized_keys" in commands[0]


def test_public_key_denial_prints_key_and_no_consent_does_not_send_command(
    box, tmp_path, monkeypatch
):
    ssh = tmp_path / ".ssh"
    ssh.mkdir()
    public = "ssh-ed25519 cHVibGljLWtleQ== workstation"
    (ssh / "cao-box-1_ed25519").write_text("private", encoding="utf-8")
    (ssh / "cao-box-1_ed25519.pub").write_text(public, encoding="utf-8")
    runner = FakeRunner()

    def denied(argv, timeout=15.0):
        result = FakeRunner.run(runner, argv, timeout)
        if argv[0] == "ssh":
            return RunResult(255, stderr="Permission denied (publickey).")
        return result

    monkeypatch.setattr(runner, "run", denied)
    monkeypatch.setattr("cli_agent_orchestrator.services.remote.connect.check_box", lambda *_: [])
    messages: list[str] = []
    connect(
        box,
        runner,
        tmp_path,
        lambda action: not action.startswith("Install SSH public key"),
        messages.append,
        no_attach=True,
    )
    assert f"BOX_SSH_PUBLIC_KEY={public}" in messages
    assert not any("authorized_keys" in " ".join(argv) for argv in runner.argv)


@pytest.mark.parametrize("status, expected", [("Failed", "failed"), ("TimedOut", "failed")])
def test_public_key_command_failure_is_clear_fix(box, tmp_path, monkeypatch, status, expected):
    ssh = tmp_path / ".ssh"
    ssh.mkdir()
    public = "ssh-ed25519 cHVibGljLWtleQ== workstation"
    (ssh / "cao-box-1_ed25519").write_text("private", encoding="utf-8")
    (ssh / "cao-box-1_ed25519.pub").write_text(public, encoding="utf-8")
    runner = FakeRunner()

    invocation_count = 0

    def result(argv, timeout=15.0):
        nonlocal invocation_count
        command = tuple(argv)
        runner.argv.append(command)
        if command[0] == "ssh":
            return RunResult(255, stderr="Permission denied (publickey).")
        if "send-command" in command:
            return RunResult(0, json.dumps({"Command": {"CommandId": "cmd-1"}}))
        if "get-command-invocation" in command:
            invocation_count += 1
            if invocation_count == 1:
                return RunResult(
                    0,
                    json.dumps(
                        {
                            "Status": "Success",
                            "StandardOutputContent": "ssh-ed25519 c2FmZS1rZXk=\n",
                        }
                    ),
                )
            return RunResult(0, json.dumps({"Status": status}))
        return RunResult(0, "herdr 1.0")

    monkeypatch.setattr(runner, "run", result)
    monkeypatch.setattr("cli_agent_orchestrator.services.remote.connect.check_box", lambda *_: [])
    messages: list[str] = []
    connect(box, runner, tmp_path, lambda _: True, messages.append, no_attach=True)
    assert any(line.startswith(f"FIX  ssh key: SSM Run Command {status}") for line in messages)


def test_remove_ssh_artifacts_preserves_other_blocks_and_is_idempotent(box, tmp_path):
    update_ssh_config(box, tmp_path)
    ssh = tmp_path / ".ssh"
    config = ssh / "config"
    other = "\nHost personal\n  HostName example.test\n"
    with config.open("a", encoding="utf-8", newline="") as handle:
        handle.write(other)
    known = ssh / "cao_known_hosts"
    known.write_text(
        "cao-box-1 ssh-ed25519 c2FmZQ==\ncao-box-10 ssh-ed25519 c2FmZQ==\nother ssh-ed25519 b3RoZXI=\n",
        encoding="utf-8",
    )
    assert remove_ssh_artifacts(box, tmp_path)
    assert config.read_text(encoding="utf-8") == other
    assert known.read_text(encoding="utf-8") == (
        "cao-box-10 ssh-ed25519 c2FmZQ==\nother ssh-ed25519 b3RoZXI=\n"
    )
    assert stat.S_IMODE(config.stat().st_mode) == 0o600
    assert stat.S_IMODE(known.stat().st_mode) == 0o600
    assert not remove_ssh_artifacts(box, tmp_path)


def test_remove_ssh_artifacts_handles_missing_files(box, tmp_path):
    assert not remove_ssh_artifacts(box, tmp_path)


@pytest.mark.parametrize("separator", ["\x0c", "\x1c", "\x1d", "\x1e", "\x85", "\u2028", "\u2029"])
def test_remove_keeps_other_host_comment_with_linebreak_characters(box, tmp_path, separator):
    ssh = tmp_path / ".ssh"
    ssh.mkdir()
    known = ssh / "cao_known_hosts"
    original = f"other ssh-ed25519 QQ== comment{separator}cao-{box.name} x\nnext ssh-ed25519 QQ==\n"
    known.write_text(original, encoding="utf-8", newline="")
    assert not has_ssh_artifacts(box, tmp_path)
    assert not remove_ssh_artifacts(box, tmp_path)
    assert known.read_text(encoding="utf-8") == original


def test_remove_preserves_other_host_bytes_and_crlf(box, tmp_path):
    ssh = tmp_path / ".ssh"
    ssh.mkdir()
    known = ssh / "cao_known_hosts"
    other = "other ssh-ed25519 QQ== comment\x0ccao-box-1 x\r\n"
    bare = "cao-box-1\r\n"
    nbsp = "cao-box-1\u00a0ssh-ed25519 QQ==\r\n"
    target = "cao-box-1\tssh-ed25519 c2FmZS1rZXk=\r\n"
    known.write_text(other + bare + nbsp + target, encoding="utf-8", newline="")
    assert has_ssh_artifacts(box, tmp_path)
    assert remove_ssh_artifacts(box, tmp_path)
    assert known.read_bytes() == (other + bare + nbsp).encode("utf-8")


def test_pin_rekey_preserves_other_host_comment_and_crlf(box, tmp_path):
    ssh = tmp_path / ".ssh"
    ssh.mkdir()
    known = ssh / "cao_known_hosts"
    other = "other ssh-ed25519 QQ== comment\x0ccao-box-1 x\r\n"
    known.write_text(other, encoding="utf-8", newline="")
    assert ensure_host_key(box, FakeRunner(), tmp_path)
    assert known.read_bytes() == (other + "cao-box-1 ssh-ed25519 c2FmZS1rZXk=\r\n").encode("utf-8")
    assert not ensure_host_key(box, FakeRunner(), tmp_path)


def test_pin_append_separates_unterminated_foreign_line(box, tmp_path):
    ssh = tmp_path / ".ssh"
    ssh.mkdir()
    known = ssh / "cao_known_hosts"
    known.write_bytes(b"other ssh-ed25519 b3RoZXI=")
    assert ensure_host_key(box, FakeRunner(), tmp_path)
    assert known.read_bytes() == (
        b"other ssh-ed25519 b3RoZXI=\ncao-box-1 ssh-ed25519 c2FmZS1rZXk=\n"
    )


@pytest.mark.parametrize(
    ("arguments", "input_text", "expected_cleanup"),
    [
        (["--yes"], None, True),
        ([], "n\n", False),
    ],
)
def test_remote_remove_cleanup_requires_consent(
    box, tmp_path, monkeypatch, arguments, input_text, expected_cleanup
):
    calls: list[object] = []
    monkeypatch.setattr("cli_agent_orchestrator.cli.commands.remote.load", lambda _: box)
    monkeypatch.setattr(
        "cli_agent_orchestrator.cli.commands.remote.remove", lambda _: calls.append("remove")
    )
    monkeypatch.setattr(
        "cli_agent_orchestrator.cli.commands.remote.has_ssh_artifacts", lambda *_: True
    )
    monkeypatch.setattr(
        "cli_agent_orchestrator.cli.commands.remote.remove_ssh_artifacts",
        lambda actual_box, home: calls.append((actual_box, home)),
    )
    monkeypatch.setattr("cli_agent_orchestrator.cli.commands.remote.Path.home", lambda: tmp_path)
    result = CliRunner().invoke(cli, ["remote", "remove", box.name, *arguments], input=input_text)
    assert result.exit_code == (0 if expected_cleanup else 1)
    if expected_cleanup:
        assert calls == [(box, tmp_path), "remove"]
    else:
        assert not calls


def test_remote_remove_no_input_keeps_registration_and_entries(box, tmp_path, monkeypatch):
    from cli_agent_orchestrator.services.remote import registry

    monkeypatch.setattr(registry, "CAO_HOME_DIR", tmp_path / "cao")
    monkeypatch.setattr("cli_agent_orchestrator.cli.commands.remote.Path.home", lambda: tmp_path)
    registry.save(box)
    update_ssh_config(box, tmp_path)
    config = tmp_path / ".ssh" / "config"
    before = config.read_bytes()
    result = CliRunner().invoke(cli, ["remote", "remove", box.name], input="")
    assert result.exit_code == 1
    assert registry.load(box.name) == box
    assert config.read_bytes() == before


@pytest.mark.parametrize("separator", [" ", "\t"])
def test_remote_remove_pin_only_requires_consent(box, tmp_path, monkeypatch, separator):
    from cli_agent_orchestrator.services.remote import registry

    monkeypatch.setattr(registry, "CAO_HOME_DIR", tmp_path / "cao")
    monkeypatch.setattr("cli_agent_orchestrator.cli.commands.remote.Path.home", lambda: tmp_path)
    registry.save(box)
    ssh = tmp_path / ".ssh"
    ssh.mkdir()
    (ssh / "config").write_text("Host personal\n  User me\n", encoding="utf-8")
    known = ssh / "cao_known_hosts"
    original = f"cao-{box.name}{separator}ssh-ed25519 c2FmZS1rZXk=\nother ssh-ed25519 b3RoZXI=\n"
    known.write_text(original, encoding="utf-8")
    declined = CliRunner().invoke(cli, ["remote", "remove", box.name], input="n\n")
    assert declined.exit_code == 1
    assert "remove" in declined.output.lower()
    assert registry.load(box.name) == box
    assert known.read_text(encoding="utf-8") == original
    approved = CliRunner().invoke(cli, ["remote", "remove", box.name, "--yes"])
    assert approved.exit_code == 0
    assert known.read_text(encoding="utf-8") == "other ssh-ed25519 b3RoZXI=\n"
    assert (ssh / "config").read_text(encoding="utf-8") == "Host personal\n  User me\n"


def test_runtime_connect_error_is_exit_one(box, tmp_path, monkeypatch):
    monkeypatch.setattr("cli_agent_orchestrator.cli.commands.remote.load", lambda _: box)

    def failure(*args, **kwargs):
        raise ConnectError("SSM Run Command failed")

    monkeypatch.setattr("cli_agent_orchestrator.cli.commands.remote.connect", failure)
    result = CliRunner().invoke(cli, ["remote", "connect", box.name, "--yes"])
    assert result.exit_code == 1
    assert "SSM Run Command failed" in result.output
    assert "Usage:" not in result.output


def test_connect_help_says_rekey_covers_invalid_and_duplicate_pins():
    result = CliRunner().invoke(cli, ["remote", "connect", "--help"])
    assert result.exit_code == 0
    assert "changed, invalid or duplicate" in " ".join(result.output.split())


@pytest.mark.parametrize("answer", [True, False])
def test_commented_pin_rekey_shows_its_old_fingerprint(box, tmp_path, answer):
    ssh = tmp_path / ".ssh"
    ssh.mkdir()
    pin = ssh / "cao_known_hosts"
    original = "cao-box-1 ssh-ed25519 b2xkLWtleQ== note\n"
    pin.write_text(original, encoding="utf-8")
    events: list[str] = []
    if answer:
        assert _rekey_events(box, tmp_path, answer, events)
        assert pin.read_text(encoding="utf-8") == f"cao-box-1 {SAFE_PIN}\n"
    else:
        with pytest.raises(ConnectError, match="declined"):
            _rekey_events(box, tmp_path, answer, events)
        assert pin.read_text(encoding="utf-8") == original
    assert events == _expected_events(
        [f"Old host key fingerprint for cao-box-1: {_fingerprint('ssh-ed25519 b2xkLWtleQ==')}"],
        f"Replace invalid pinned host key in {pin} for cao-box-1",
    )


@pytest.mark.parametrize("separator", ["\x0c", "\r"])
def test_mid_line_config_marker_is_not_an_artifact(box, tmp_path, monkeypatch, separator):
    from cli_agent_orchestrator.services.remote import registry
    from cli_agent_orchestrator.services.remote.connect import MARKER

    ssh = tmp_path / ".ssh"
    ssh.mkdir()
    config = ssh / "config"
    original = f"# note{separator}{MARKER.format(host='cao-box-1')}\nHost personal\n  User me\n"
    config.write_text(original, encoding="utf-8", newline="")
    assert not has_ssh_artifacts(box, tmp_path)
    monkeypatch.setattr(registry, "CAO_HOME_DIR", tmp_path / "cao")
    monkeypatch.setattr("cli_agent_orchestrator.cli.commands.remote.Path.home", lambda: tmp_path)
    registry.save(box)
    result = CliRunner().invoke(cli, ["remote", "remove", box.name], input="")
    assert result.exit_code == 0
    assert "Remove managed SSH entries" not in result.output
    assert not registry.path_for(box.name).exists()
    assert config.read_bytes() == original.encode("utf-8")


def test_unparseable_config_markers_count_as_artifacts(box, tmp_path):
    from cli_agent_orchestrator.services.remote.connect import MARKER

    ssh = tmp_path / ".ssh"
    ssh.mkdir()
    (ssh / "config").write_text(f"{MARKER.format(host='cao-box-1')}\nHost x\n", encoding="utf-8")
    assert has_ssh_artifacts(box, tmp_path)


def test_remove_end_marker_only_config_refuses_and_says_what_to_fix(box, tmp_path, monkeypatch):
    # CAO never writes an end marker alone, so the block was edited by hand. Keep the
    # registration and the file, and name the file and the lines to fix.
    from cli_agent_orchestrator.services.remote import registry
    from cli_agent_orchestrator.services.remote.connect import END_MARKER

    monkeypatch.setattr(registry, "CAO_HOME_DIR", tmp_path / "cao")
    monkeypatch.setattr("cli_agent_orchestrator.cli.commands.remote.Path.home", lambda: tmp_path)
    registry.save(box)
    config = tmp_path / ".ssh" / "config"
    config.parent.mkdir()
    original = (
        f"Host cao-box-1\n  HostName i-0123456789abcdef\n{END_MARKER.format(host='cao-box-1')}\n"
    )
    config.write_text(original, encoding="utf-8")
    assert has_ssh_artifacts(box, tmp_path)
    result = CliRunner().invoke(cli, ["remote", "remove", box.name, "--yes"])
    assert result.exit_code == 1
    assert "Traceback" not in result.output
    assert result.output.count("SSH config has out-of-order CAO markers") == 1
    assert str(config) in result.output
    assert "fix or delete the CAO marker lines for cao-box-1" in result.output
    assert "Removed remote box" not in result.output
    assert registry.load(box.name) == box
    assert config.read_text(encoding="utf-8") == original
    assert not (config.parent / "config.cao-backup").exists()


def test_remove_ignores_another_box_end_marker_only(box, tmp_path, monkeypatch):
    # A stray end marker for a different box is not this box's entry: unregister, exit 0.
    from cli_agent_orchestrator.services.remote import registry
    from cli_agent_orchestrator.services.remote.connect import END_MARKER

    monkeypatch.setattr(registry, "CAO_HOME_DIR", tmp_path / "cao")
    monkeypatch.setattr("cli_agent_orchestrator.cli.commands.remote.Path.home", lambda: tmp_path)
    registry.save(box)
    config = tmp_path / ".ssh" / "config"
    config.parent.mkdir()
    original = f"{END_MARKER.format(host='cao-box-2')}\nHost personal\n  User me\n"
    config.write_text(original, encoding="utf-8")
    assert not has_ssh_artifacts(box, tmp_path)
    result = CliRunner().invoke(cli, ["remote", "remove", box.name], input="")
    assert result.exit_code == 0, result.output
    assert "Remove managed SSH entries" not in result.output
    assert not registry.path_for(box.name).exists()
    assert config.read_text(encoding="utf-8") == original
