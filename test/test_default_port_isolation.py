"""Test processes never contact a developer's server on the default port."""

import os
import socket
import subprocess
import sys
from pathlib import Path

import pytest


@pytest.mark.parametrize("host", ["127.0.0.1", "::1", "localhost", "0.0.0.0", "::", b"127.0.0.1"])
@pytest.mark.parametrize("method", ["connect", "connect_ex"])
def test_default_cao_port_is_rejected(host, method, expect_default_cao_port_hit):
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
        with pytest.raises(AssertionError, match="Test isolation.*default loopback port 9889"):
            getattr(connection, method)((host, 9889))


def test_default_port_rejection_precedes_socket_address_validation(expect_default_cao_port_hit):
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
        with pytest.raises(AssertionError, match="Test isolation.*default loopback port 9889"):
            connection.connect(("127.0.0.1", 9889))


@pytest.mark.parametrize("inherited_port", [None, "9889"])
def test_imported_constants_use_isolated_port_in_child(inherited_port):
    environment = os.environ.copy()
    environment.pop("CAO_API_PORT", None)
    environment["CAO_API_HOST"] = "example.invalid"
    if inherited_port is not None:
        environment["CAO_API_PORT"] = inherited_port
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            "import test.conftest; from cli_agent_orchestrator.constants import SERVER_PORT, SERVER_HOST; print(SERVER_PORT, SERVER_HOST)",
        ],
        capture_output=True,
        text=True,
        check=True,
        env=environment,
        cwd=Path(__file__).resolve().parents[1],
    )
    assert result.stdout.strip() == "1 127.0.0.1"


@pytest.mark.parametrize(
    "fixture_source",
    [
        "",
        "@pytest.fixture(scope='module')\n"
        "def swallowed_hit():\n"
        "    try:\n"
        "        with socket.socket(socket.AF_UNIX) as connection:\n"
        "            connection.connect(('127.0.0.1', 9889))\n"
        "    except Exception:\n"
        "        pass\n",
    ],
)
def test_swallowed_default_port_hit_fails_the_test(tmp_path, fixture_source):
    probe = tmp_path / "test_swallowed.py"
    probe.write_text(
        "import socket\nimport pytest\n"
        + fixture_source
        + ("def test_swallowed(swallowed_hit):\n" if fixture_source else "def test_swallowed():\n")
        + (
            "    try:\n"
            "        with socket.socket(socket.AF_UNIX) as connection:\n"
            "            connection.connect(('127.0.0.1', 9889))\n"
            "    except Exception:\n"
            "        pass\n"
            if not fixture_source
            else "    assert swallowed_hit is None\n"
        )
    )
    environment = os.environ.copy()
    root = str(Path(__file__).resolve().parents[1])
    environment["PYTHONPATH"] = os.pathsep.join(filter(None, (root, environment.get("PYTHONPATH"))))
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "-p",
            "test.conftest",
            str(probe),
            "-q",
            "-p",
            "no:cacheprovider",
            "--basetemp",
            str(tmp_path / "child-basetemp"),
        ],
        capture_output=True,
        text=True,
        env=environment,
        cwd=root,
    )
    assert result.returncode != 0
    assert "Test isolation" in result.stdout
    assert "test_swallowed" in result.stdout
    assert "('127.0.0.1', 9889)" in result.stdout
